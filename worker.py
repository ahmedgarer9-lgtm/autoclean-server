"""Retry durable completion markers, receipt settlement, released holds and policy updates."""
import logging,os,time
from google.cloud import firestore
from google.api_core.exceptions import FailedPrecondition,NotFound
from service import initialize
from firebase_admin import firestore as admin_store
from ledger import earn,settle,recheck_page
from subscriptions import finish

def pending_completion(db,snap):
    row=snap.to_dict()
    if row.get('status')!='completed': raise ValueError('Unexpected completion marker')
    # The operational rules allow this marker only on the washing-to-completed transition,
    # with all benefit fields unchanged. They freeze this revision until its acknowledgement.
    before={**row,'status':'washing'}
    if row.get('subscriptionTerm'):
        finish(db,snap.id,before,row,snap.update_time)
    else:
        earn(db,snap.id,before,row,snap.update_time)
    try:
        snap.reference.update({'benefitPending':firestore.DELETE_FIELD},
                              option=db.write_option(last_update_time=snap.update_time))
    except (FailedPrecondition,NotFound):
        pass  # A concurrent worker acknowledged it first.

def sweep(db):
    for snap in db.collection('bookings').where('benefitPending','==',True).stream():
        pending_completion(db,snap)
    for hold in db.collection('subscriptionReservations').where('state','==','held').stream():
        booking=db.collection('bookings').document(hold.id).get()
        row=booking.to_dict() or {}
        if not row or row.get('status')=='cancelled':
            finish(db,hold.id,{'subscriptionTerm':hold.get('term'),'status':'pending'},row,booking.read_time)
    for marker in db.collection('loyaltyBookings').where('credited','==',False).stream():
        settle(db,marker.id)
    policy=db.collection('loyaltyConfig').document('earning').get()
    state=db.collection('benefitWorker').document('policy')
    if policy.exists and (state.get().to_dict() or {}).get('revision')!=policy.update_time:
        cursor=None
        while True:
            cursor=recheck_page(db,cursor)
            if not cursor:break
        state.set({'revision':policy.update_time})

if __name__=='__main__':
    db=admin_store.client(initialize())
    while True:
        try:sweep(db)
        except Exception:logging.exception('Benefit sweep will retry')
        time.sleep(max(10,int(os.getenv('SWEEP_SECONDS','60'))))
