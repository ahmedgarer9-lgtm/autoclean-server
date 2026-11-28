import re
from hashlib import sha256
from calendar import monthrange
from decimal import Decimal
from urllib.parse import unquote, urlsplit
from datetime import datetime, timezone
from uuid import UUID
from zoneinfo import ZoneInfo
from google.cloud import firestore
from firebase_admin import auth

LEGACY_WORKERS = {'VIpOs8fhg9Rv8KUhAXWRUExgl793','aTC6X6EsdiZyW8dHhz7aPoFBSmy2'}
OWNER = 'dR74frR5WePhIkyIVmI11mb77L93'

def term_end(start, months):
    month = start.month - 1 + months
    year = start.year + month // 12
    month = month % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, monthrange(year, month)[1]))

def identifier(value):
    if not isinstance(value, str) or not value or '/' in value or len(value.encode()) > 1500:
        raise ValueError('معرف غير صالح')
    return value

def booking_location(link):
    if not isinstance(link, str) or len(link)>2000 or re.search(r'[^!-~]|\\',link):
        raise ValueError('رابط الموقع غير صالح')
    parts=urlsplit(link)
    host,path=parts.netloc,parts.path
    if parts.scheme!='https' or parts.fragment:
        raise ValueError('رابط الموقع غير صالح')
    if not parts.query and ((host=='maps.app.goo.gl' and re.fullmatch(r'/[A-Za-z0-9_-]{5,128}',path))
            or (host=='goo.gl' and re.fullmatch(r'/maps/[A-Za-z0-9_-]{5,128}',path))):
        return link
    if host=='www.google.com':
        if path=='/maps/search/':
            num=r'-?[0-9]{1,3}(?:\.[0-9]{1,15})?'
            match=re.fullmatch(r'api=1&query=('+num+r')%2C('+num+r')',parts.query)
            if match and abs(Decimal(match[1]))<=90 and abs(Decimal(match[2]))<=180:
                return link
        if not parts.query and re.fullmatch(r'/maps/place/[^/]+(?:/[^/]+)*/?',path):
            decoded=unquote(path)
            if not re.search(r'[\x00-\x1f\x7f\\]',decoded) and not {'.','..'}.intersection(decoded.split('/')):
                return link
    raise ValueError('اختر رابط موقع من Google Maps')

def configured_plan(ref, tx, plan_id):
    if not isinstance(plan_id,str) or not re.fullmatch(r'(?:[12]|pkg_[a-f0-9]{32})',plan_id):
        raise ValueError('الباقة غير صالحة')
    config=ref('subscriptionPlans',plan_id).get(transaction=tx).to_dict() or {}
    if config.get('retired') is True:
        raise ValueError('الباقة اتحذفت من الاختيارات الجديدة')
    if plan_id in ('1','2'):
        months=int(plan_id)
        name='اشتراك غسيل شهر' if months==1 else 'اشتراك غسيل شهرين'
    else:
        months,name=config.get('months'),config.get('name')
        if type(months) is not int or months not in (1,2) or not isinstance(name,str) or not 1<=len(name.strip())<=80:
            raise ValueError('اسم أو مدة الباقة غير صالحة')
        name=name.strip()
    qty,price=config.get('monthlyWashes'),config.get('unitPiastres')
    if not all(type(x) is int and x>0 for x in (qty,price)) or qty*months>=2**63:
        raise ValueError('احفظ الباقة المختارة من قسم الاشتراكات أولاً')
    return {'planId':plan_id,'planName':name,'months':months,'monthlyWashes':qty,'unitPiastres':price,
            'totalPiastres':str(qty*months*price),'quota':qty*months}

def fresh_term(plan,uid,prior,now):
    return {**plan,'customerId':uid,'startsAt':now,
            'expiresAt':term_end(now.astimezone(ZoneInfo('Africa/Cairo')),plan['months']).astimezone(timezone.utc),
            'used':0,'reserved':0,'previous':prior}

def known_customer(uid, profile):
    return uid != OWNER and uid not in LEGACY_WORKERS and (profile is None or
        (profile.get('role')=='customer' and profile.get('active') is True))

def linked_contact_id(uid):
    return 'u_'+sha256(uid.encode()).hexdigest()

def staff_required(db,actor):
    caller=db.collection('users').document(actor).get().to_dict() or {}
    if actor!=OWNER and not (caller.get('role')=='admin' and caller.get('active') is True):
        raise PermissionError()

def contact_directory(db,actor,data,fb):
    staff_required(db,actor)
    contacts=db.collection('adminCustomerDirectory')
    action=data['action']
    if action=='adminContactsList':
        cursor=data.get('after','')
        query=contacts.order_by('__name__').limit(150)
        if cursor:
            if not isinstance(cursor,str) or not re.fullmatch(r'(?:c_[0-9a-f]{32}|u_[0-9a-f]{64})',cursor):raise ValueError()
            query=query.start_after({'__name__':contacts.document(cursor)})
        docs=list(query.get())
        keys=('name','phone','car','address','customerUid','archived','revision')
        return {'contacts':[{'id':x.id,**{k:x.to_dict().get(k) for k in keys}} for x in docs],
                'after':docs[-1].id if len(docs)==150 else ''}
    linked=data.get('customerUid','')
    contact_id=data.get('contactId','')
    if linked:
        identifier(linked)
        linked_id=linked_contact_id(linked)
        if contact_id and contact_id!=linked_id:raise ValueError()
        contact_id=linked_id
    if not isinstance(contact_id,str) or not re.fullmatch(r'(?:c_[0-9a-f]{32}|u_[0-9a-f]{64})',contact_id):raise ValueError()
    if contact_id.startswith('u_')!=bool(linked):raise ValueError()
    revision=data.get('revision')
    if type(revision) is not int or revision<0:raise ValueError()
    if action=='adminContactArchive' and type(data.get('archived')) is not bool:raise ValueError()
    if not revision and linked:
        try: user=auth.get_user(linked,app=fb)
        except auth.UserNotFoundError:raise ValueError() from None
        if user.disabled:raise ValueError()
    doc=contacts.document(contact_id)
    @firestore.transactional
    def store(tx):
        if actor!=OWNER:
            caller=db.collection('users').document(actor).get(transaction=tx).to_dict() or {}
            if caller.get('role')!='admin' or caller.get('active') is not True:raise PermissionError()
        old=doc.get(transaction=tx).to_dict() or {}
        if old.get('revision',0)!=revision or (old and old.get('customerUid','')!=linked):raise ValueError('البيانات اتغيّرت، حدّث القائمة')
        if not old and linked:
            profile=db.collection('users').document(linked).get(transaction=tx).to_dict()
            if not known_customer(linked,profile):raise ValueError()
        changes={}
        if action=='adminContactSave' or not old:
            for field,bound in [('name',80),('phone',24),('car',100),('address',250)]:
                value=data.get(field,'')
                if not isinstance(value,str) or len(value.strip())>bound or (field=='name' and not value.strip()):raise ValueError()
                changes[field]=value.strip()
        if action=='adminContactArchive':
            changes['archived']=data['archived']
        else:
            changes['archived']=old.get('archived',False)
        tx.set(doc,{**changes,'revision':revision+1,'customerUid':linked,'updatedAt':firestore.SERVER_TIMESTAMP},merge=True)
        return {'ok':True}
    return store(db.transaction())

def find_customer(db,actor,data,fb):
    staff_required(db,actor)
    email=data.get('email')
    if not isinstance(email,str) or len(email)>254 or not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+',email.strip()):
        raise ValueError('أدخل البريد الإلكتروني المسجل')
    try:
        account=auth.get_user_by_email(email.strip(),app=fb)
    except auth.UserNotFoundError:
        return {'found':False}
    profile=db.collection('users').document(account.uid).get().to_dict()
    contact=db.collection('adminCustomerDirectory').document(linked_contact_id(account.uid)).get().to_dict() or {}
    if account.disabled or not known_customer(account.uid,profile) or contact.get('archived') is True:
        return {'found':False}
    display=(profile or {}).get('name') or account.display_name or ''
    return {'found':True,'uid':account.uid,'name':str(display)[:80]}

def command(db, actor, data, fb=None):
    action = data.get('action')
    if action=='adminCustomerLookup':
        return find_customer(db,actor,data,fb)
    if action in ('adminContactsList','adminContactSave','adminContactArchive'):
        return contact_directory(db,actor,data,fb)
    key = UUID(data['requestId']).hex if action not in ('adminQuote','adminPackageQuote') else None
    marker = db.collection('subscriptionOperations').document(key) if key else None
    def ref(collection, key):
        return db.collection(collection).document(identifier(key))

    @firestore.transactional
    def run(tx):
        now = datetime.now(timezone.utc)
        profile = ref('users',actor).get(transaction=tx).to_dict() or {}
        if action in ('activate','renew','adminBook','adminQuote','adminBookPlan','adminPackageQuote','adminBookPackage'):
            if actor != OWNER and not (profile.get('active') is True and profile.get('role')=='admin'):
                raise PermissionError()
            explicit = data.get('customerId')
            directory_uid=data.get('authCustomerUid')
            if directory_uid is not None:
                if action not in ('adminPackageQuote','adminBookPackage') or 'booking' in data or 'customerId' in data:
                    raise ValueError('اختر حساب عميل واحد')
                uid=identifier(directory_uid)
                target=ref('users',uid).get(transaction=tx).to_dict()
                if not known_customer(uid,target):
                    raise ValueError('حساب العميل غير متاح')
                try:
                    account=auth.get_user(uid,app=fb)
                except auth.UserNotFoundError:
                    raise ValueError('حساب العميل غير متاح') from None
                if account.disabled or not account.email:
                    raise ValueError('حساب العميل غير متاح')
            elif explicit is not None:
                uid = identifier(explicit)
                target = ref('users',uid).get(transaction=tx).to_dict()
                if 'booking' in data or not target or target.get('role') != 'customer' or target.get('active') is not True:
                    raise ValueError('اختر حساب عميل نشط')
            else:
                booking = ref('bookings',data['booking']).get(transaction=tx).to_dict() or {}
                uid = identifier(booking.get('customerId'))
                target = ref('users',uid).get(transaction=tx).to_dict()
            if uid == OWNER or uid in LEGACY_WORKERS or (target and (target.get('role') != 'customer' or target.get('active') is not True)):
                raise ValueError('حساب العميل غير متاح')
        elif action == 'book':
            if actor == OWNER or (not profile and actor in LEGACY_WORKERS) or (profile and (profile.get('active') is not True or profile.get('role') != 'customer')):
                raise PermissionError()
            uid = actor
        else:
            raise ValueError('طلب غير صالح')
        old = marker.get(transaction=tx).to_dict() if marker else None
        if old:
            if old['actor'] != actor or old['request'] != data:
                raise ValueError('معرف العملية مستخدم')
            return {'ok':True,'bookingId':key} if action in ('book','adminBook','adminBookPlan','adminBookPackage') else {'ok':True}
        if action in ('adminPackageQuote','adminBookPackage'):
            directory=ref('adminCustomerDirectory',linked_contact_id(uid)).get(transaction=tx).to_dict() or {}
            if directory.get('archived') is True:raise ValueError('العميل مؤرشف')
        account = ref('subscriptionAccounts',uid)
        current = account.get(transaction=tx).to_dict() or {}
        prior = current.get('term')
        term = ref('subscriptionTerms',prior) if prior else None
        state = term.get(transaction=tx).to_dict() if term else None
        if action == 'adminQuote':
            remaining = max(0,state['quota']-state['used']-state['reserved']) if state and state['expiresAt'] > now else 0
            return {'term':prior or '', 'remaining':remaining, 'months':state.get('months',0) if state else 0,
                    'active':bool(state and state['expiresAt'] > now and state['used'] < state['quota'])}
        if action in ('renew','activate'):
            if (action=='renew') != bool(prior) or data.get('previous','') != (prior or ''):
                raise ValueError('راجع حالة الاشتراك قبل التفعيل أو التجديد')
            if state and state['used'] < state['quota'] and now < state['expiresAt']:
                raise ValueError('الاشتراك الحالي ما زال سارياً')
            selected=data.get('planId')
            if selected is None:
                months=data['months']
                if type(months) is not int or months not in (1,2):
                    raise ValueError('مدة الباقة غير صالحة')
                selected=str(months)
            plan=configured_plan(ref,tx,selected)
            tx.create(ref('subscriptionTerms',key),fresh_term(plan,uid,prior,now))
            tx.set(account,{'term':key})
        else:
            create_term = False
            booking_term = prior
            if action in ('adminBookPlan','adminPackageQuote','adminBookPackage'):
                if action=='adminBookPlan':
                    months=data.get('months')
                    if type(months) is not int or months not in (1,2):
                        raise ValueError('مدة الباقة غير صالحة')
                    selected=str(months)
                else:
                    selected=data.get('planId')
                    if selected=='active' and action=='adminPackageQuote':
                        if not state or state['used']>=state['quota'] or now>=state['expiresAt']:
                            raise ValueError('مفيش باقة سارية للحساب')
                        selected=state.get('planId',str(state['months']))
                    if not isinstance(selected,str) or not re.fullmatch(r'(?:[12]|pkg_[a-f0-9]{32})',selected):
                        raise ValueError('اختار باقة اشتراك صالحة')
                if state and state['used'] < state['quota'] and now < state['expiresAt']:
                    existing_plan=state.get('planId',str(state['months']))
                    if selected!=existing_plan:
                        raise ValueError('للعميل اشتراك سارٍ على باقة مختلفة. اختر باقته الحالية.')
                    months=state['months']
                else:
                    plan=configured_plan(ref,tx,selected)
                    months=plan['months']
                    state=fresh_term(plan,uid,prior,now)
                    create_term=True
                    booking_term=key
            elif not state or prior != data['term']:
                raise ValueError('لا توجد غسلات متاحة للحجز في هذا الاشتراك')
            if now >= state['expiresAt'] or state['quota'] <= state['used']+state['reserved']:
                raise ValueError('لا توجد غسلات متاحة للحجز في هذا الاشتراك')
            package={}
            if action in ('adminPackageQuote','adminBookPackage'):
                package_name=state.get('planName') or ('اشتراك غسيل شهر' if months==1 else 'اشتراك غسيل شهرين')
                quote={'customerUid':uid,'planId':selected,'planName':package_name,'months':months,'quota':str(state['quota']),'totalPiastres':str(state['totalPiastres']),
                       'unitPiastres':str(state['unitPiastres']), 'existingTerm':'' if create_term else prior}
                if action=='adminPackageQuote':
                    return quote
                if data.get('expectedPackage')!=quote:
                    raise ValueError('بيانات الباقة اتغيّرت؛ راجعها قبل الحجز')
                service_id=f'subscription-plan-{selected}'
                service_name=package_name
                package={'subscriptionPlanId':selected,'subscriptionPackageTotalPiastres':quote['totalPiastres'],
                         'subscriptionPackageWashCount':state['quota']}
            else:
                service_id=data['serviceId']
                service=ref('services',service_id).get(transaction=tx).to_dict() or {}
                if not service.get('name') or service.get('active') is False or service.get('deleted'):
                    raise ValueError('الخدمة غير متاحة')
                service_name=service['name']
            details = {}
            for field,lo,hi in [('name',1,80),('phone',8,16),('car',0,100),('address',0,250),('appointment',0,30)]:
                value = data.get(field)
                if not isinstance(value,str) or not lo <= len(value.strip()) <= hi:
                    raise ValueError('راجع بيانات الحجز')
                details[field]=value.strip()
            if action in ('adminBook','adminBookPlan','adminBookPackage') and 'locationLink' in data:
                details['locationLink']=booking_location(data['locationLink'])
            if details['appointment']:
                scheduled=datetime.strptime(details['appointment'],'%Y-%m-%d %H:%M').replace(tzinfo=ZoneInfo('Africa/Cairo'))
                if not now < scheduled < state['expiresAt']:
                    raise ValueError('اختر موعداً خلال مدة الاشتراك')
            if action in ('adminBookPlan','adminBookPackage') and not details['address'] and not details.get('locationLink'):
                raise ValueError('اختر الموقع أو اكتب وصف العنوان')
            if create_term:
                tx.create(ref('subscriptionTerms',booking_term),{**state,'reserved':1})
                tx.set(account,{'term':booking_term})
            else:
                tx.update(term,{'reserved':state['reserved']+1})
            tx.create(ref('bookings',key),{**details,**package,'customerId':uid,'serviceId':service_id,'serviceName':service_name,
                'status':'pending','workerIds':[],'price':0,'mode':'later' if details['appointment'] else 'now',
                'subscriptionExpiresAt':state['expiresAt'],'paymentMethod':'subscription','paymentReference':'','paymentStatus':'covered','subscriptionTerm':booking_term,'subscriptionMonths':state['months'],
                'createdAt':firestore.SERVER_TIMESTAMP,'updatedAt':firestore.SERVER_TIMESTAMP})
            tx.create(ref('subscriptionReservations',key),{'term':booking_term,'customerId':uid,'state':'held'})
        tx.create(marker,{'actor':actor,'request':data})
        return {'ok':True,'bookingId':key} if action in ('book','adminBook','adminBookPlan','adminBookPackage') else {'ok':True}
    return run(db.transaction())

def finish(db, key, before, after, at):
    if not before.get('subscriptionTerm') or before.get('status') in ('completed','cancelled'):
        return
    status = after.get('status') if after else 'deleted'
    if status not in ('completed','cancelled','deleted'):
        return
    reservation = db.collection('subscriptionReservations').document(key)
    @firestore.transactional
    def run(tx):
        hold = reservation.get(transaction=tx).to_dict() or {}
        if hold.get('state') != 'held': return
        term = db.collection('subscriptionTerms').document(hold['term'])
        state = term.get(transaction=tx).to_dict()
        used = (status == 'completed' and before.get('status')=='washing' and after.get('subscriptionTerm')==hold['term']
                and after.get('customerId')==hold['customerId'] and not after.get('loyaltyReward') and at < state['expiresAt'])
        tx.update(term,{'reserved':state['reserved']-1,'used':state['used']+int(used)})
        tx.update(reservation,{'state':'used' if used else 'released','settledAt':at})
    run(db.transaction())
