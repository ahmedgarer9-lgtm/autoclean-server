"""All mutations are Firestore transactions. Application clients have no ledger write access."""
from google.cloud import firestore

import uuid

OWNER = 'dR74frR5WePhIkyIVmI11mb77L93'

def valid_id(value):
    return isinstance(value,str) and 0 < len(value.encode()) <= 1500 and '/' not in value and value not in ('.','..') and not value.startswith('__')

def qualifies(before, after):
    return (before.get('status') == 'washing' and after.get('status') == 'completed'
            and valid_id(after.get('customerId')) and before.get('customerId') == after['customerId']
            and isinstance(after.get('price'), (int,float)) and after['price'] > 0
            and not after.get('loyaltyReward') and not after.get('subscriptionTerm')
            and after.get('paymentMethod') != 'subscription')

def account(db, uid):
    return db.collection('loyaltyAccounts').document(uid)

def earn(db, booking, before, after, completed):
    if not qualifies(before, after):
        return
    uid = after['customerId']
    marker = db.collection('loyaltyBookings').document(booking)
    @firestore.transactional
    def apply(tx):
        if marker.get(transaction=tx).exists:
            return
        revisions=db.collection('loyaltyPolicyHistory').where('at','<=',completed).order_by('at',direction=firestore.Query.DESCENDING).limit(1)
        config=next((snap.to_dict() for snap in revisions.stream(transaction=tx)),{})
        tx.create(marker,{'uid':uid,'price':after['price'],'at':completed,'amount':config.get('amount',1),'credited':False})
    apply(db.transaction())
    settle(db,booking)

def eligibility(tx,acc,points,state,config):
    threshold=config.get('threshold',0)
    if not config.get('enabled') or state.get('reward') or not threshold or points<threshold:
        return {}
    reward=uuid.uuid4().hex
    tx.create(acc.collection('history').document(),{'type':'grant','cost':threshold,'at':firestore.SERVER_TIMESTAMP})
    return {'reward':reward,'cost':threshold}

def recheck(db,acc):
    @firestore.transactional
    def run(tx):
        config=db.collection('loyaltyConfig').document('earning').get(transaction=tx).to_dict() or {}
        state=acc.get(transaction=tx).to_dict() or {}
        grant=eligibility(tx,acc,state.get('points',0),state,config)
        if grant:
            tx.update(acc,grant)
    run(db.transaction())

def recheck_page(db,start):
    query=db.collection('loyaltyAccounts').order_by('__name__').limit(100)
    if start:
        query=query.start_after({'__name__':account(db,start)})
    rows=list(query.stream())
    for row in rows:
        recheck(db,row.reference)
    return rows[-1].id if len(rows)==100 else None

def settle(db,book):
    if not valid_id(book):
        return
    marker=db.collection('loyaltyBookings').document(book)
    @firestore.transactional
    def apply(tx):
        item=marker.get(transaction=tx).to_dict() or {}
        if item.get('credited') is not False:
            return
        current=db.collection('bookings').document(book).get(transaction=tx).to_dict() or {}
        if current.get('status')!='completed' or current.get('customerId')!=item['uid'] or current.get('price')!=item['price'] or current.get('loyaltyReward') or current.get('subscriptionTerm'):
            return
        rows=db.collection('finance').where('reference','==',book).stream(transaction=tx)
        paid=sum(r.get('amount',0) for r in (x.to_dict() for x in rows)
                 if r.get('kind')=='receipt' and not r.get('voided'))
        if round(paid,2) < round(item['price'],2):
            return
        acc=account(db,item['uid'])
        amount=item['amount']
        state=acc.get(transaction=tx).to_dict() or {}
        config=db.collection('loyaltyConfig').document('earning').get(transaction=tx).to_dict() or {}
        points=state.get('points',0)+amount
        tx.set(acc,{'points':points,**eligibility(tx,acc,points,state,config)},merge=True)
        tx.update(marker,{'credited':True})
        tx.create(acc.collection('history').document(),{'type':'earn','booking':book,'at':firestore.SERVER_TIMESTAMP,'delta':amount})
    apply(db.transaction())

def positive(value):
    if type(value) is not int or not 1 <= value <= 1000000:
        raise ValueError('أدخل عدد نقاط صحيحاً من ١ إلى ١٠٠٠٠٠٠')
    return value

def operate(db, actor, data):
    config=db.collection('loyaltyConfig').document('earning')
    if data.get('action') in ('rate','threshold','settings','toggle'):
        @firestore.transactional
        def settings_action(tx):
            if actor != OWNER:
                profile=db.collection('users').document(actor).get(transaction=tx).to_dict() or {}
                if data['action']!='settings' or profile.get('active') is not True or profile.get('role')!='admin':
                    raise PermissionError()
            settings=config.get(transaction=tx).to_dict() or {}
            if data['action']=='toggle':
                flag=data.get('enabled')
                if type(flag) is not bool or (flag and not settings.get('threshold')):
                    raise ValueError('حدد النقاط المطلوبة قبل التفعيل')
                settings['enabled']=flag
            elif data['action']!='settings':
                key='amount' if data['action']=='rate' else 'threshold'
                settings[key]=positive(data.get('amount'))
            if data['action']!='settings':
                tx.set(config,settings)
                tx.create(db.collection('loyaltyPolicyHistory').document(),{**settings,'at':firestore.SERVER_TIMESTAMP})
            return {'amount':settings.get('amount',1),'threshold':settings.get('threshold',0),'enabled':settings.get('enabled',False)}
        return settings_action(db.transaction())
    uid = data.get('uid')
    book = data.get('booking')
    action = data.get('action')
    if not valid_id(uid) or not valid_id(book) or action not in ('view','use','add','subtract','correct'):
        raise ValueError('بيانات الطلب غير صالحة')
    if action != 'view' and actor != OWNER:
        raise PermissionError()
    acc = account(db,uid)
    booking = db.collection('bookings').document(book)
    @firestore.transactional
    def apply(tx):
        if actor != OWNER:
            profile = db.collection('users').document(actor).get(transaction=tx).to_dict() or {}
            if profile.get('active') is not True or profile.get('role') != 'admin':
                raise PermissionError()
        row = booking.get(transaction=tx).to_dict() or {}
        if row.get('customerId') != uid:
            raise ValueError('الحجز غير مرتبط بحساب العميل')
        state = acc.get(transaction=tx).to_dict() or {}
        settings=config.get(transaction=tx).to_dict() or {}
        rate=settings.get('amount',1)
        cost=state.get('cost',0)
        active = state.get('reward','')
        cycle = state.get('cycle','')
        points = state.get('points',0)
        if action in ('add','subtract','correct'):
            request=data.get('requestId')
            try:
                if uuid.UUID(request).hex != request.replace('-','').lower():
                    raise ValueError()
            except (AttributeError,TypeError,ValueError):
                raise ValueError('معرف العملية غير صالح')
            audit=db.collection('loyaltyAdjustments').document(request)
            existed=audit.get(transaction=tx).to_dict()
            amount=data.get('amount')
            if type(amount) is not int or not 0<=amount<=1000000 or (action!='correct' and amount==0):
                raise ValueError('قيمة النقاط غير صالحة')
            if existed:
                if (existed['uid'],existed['action'],existed['amount'])!=(uid,action,amount):
                    raise ValueError('تعارض معرف العملية')
            else:
                if data.get('expected')!=points:
                    raise ValueError('تغير الرصيد، حدّث البيانات أولاً')
                new={'add':points+amount,'subtract':points-amount,'correct':amount}[action]
                if new<0:
                    raise ValueError('الرصيد لا يكفي')
                grant=eligibility(tx,acc,new,state,settings)
                tx.set(acc,{'points':new,**grant},merge=True)
                tx.create(audit,{'uid':uid,'actor':actor,'action':action,'amount':amount,'before':points,'after':new,'at':firestore.SERVER_TIMESTAMP})
                tx.create(acc.collection('history').document(),{'type':'adjust','delta':new-points,'at':firestore.SERVER_TIMESTAMP})
                points=new
                active=grant.get('reward',active)
                cost=grant.get('cost',cost)
        if action == 'use' and (data.get('cycle') != cycle or data.get('reward') != active):
            raise ValueError('تغيرت حالة المكافأة. حدّث البيانات')
        if action == 'use':
            if not settings.get('enabled'):
                raise ValueError('نقاط الولاء غير مفعلة')
            if row.get('subscriptionTerm') or row.get('paymentMethod')=='subscription':
                raise ValueError('هذا الحجز مغطى بالاشتراك')
            if not active or row.get('status') != 'washing' or not isinstance(row.get('price'),(int,float)) or row['price'] <= 0:
                raise ValueError('الاستخدام متاح عند إنهاء غسيل جارٍ فقط')
            # A booking with a recorded collection must be reconciled before it can be free.
            receipts = db.collection('finance').where('reference','==',book)
            if any(x.to_dict().get('kind')=='receipt' and not x.to_dict().get('voided') for x in receipts.stream(transaction=tx)):
                raise ValueError('يوجد تحصيل مسجل على الحجز')
            marker=db.collection('loyaltyBookings').document(book)
            if marker.get(transaction=tx).exists:
                raise ValueError('تم تسجيل هذا الحجز بالفعل')
            if points < cost:
                raise ValueError('الرصيد غير كافٍ')
            tx.create(marker,{'uid':uid})
            tx.update(booking,{'status':'completed','price':0,'loyaltyOriginalPrice':row['price'],'loyaltyReward':active,'updatedAt':firestore.SERVER_TIMESTAMP})
            tx.create(acc.collection('history').document(),{'type':'use','delta':-cost,'booking':book,'at':firestore.SERVER_TIMESTAMP,'actor':actor})
            cycle,active,points = active,'',points-cost
            next_reward=eligibility(tx,acc,points,{},settings)
            active=next_reward.get('reward','')
            cost=next_reward.get('cost',0)
            tx.set(acc,{'points':points,'cycle':cycle,'reward':active,'cost':cost},merge=True)
        return {'points':points,'reward':active,'cycle':cycle,'amount':rate,'threshold':settings.get('threshold',0),'cost':cost if active else 0,'washing':row.get('status')=='washing' and action!='use','owner':actor==OWNER,'enabled':settings.get('enabled',False)}
    return apply(db.transaction())
