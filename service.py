"""Callable-compatible authenticated operations; run behind an operator-managed HTTPS proxy."""
import os
from urllib.parse import urlsplit
import firebase_admin
from firebase_admin import auth, firestore
from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException
from google.api_core.exceptions import GoogleAPICallError
from ledger import operate
from subscriptions import command

def initialize():
    project = os.environ['AUTOCLEAN_PROJECT']
    hosts = [os.getenv(k) for k in ('FIREBASE_AUTH_EMULATOR_HOST','FIRESTORE_EMULATOR_HOST')]
    credentials=None
    if any(hosts):
        if not project.startswith('demo-') or not all(h and urlsplit('//'+h).hostname in ('127.0.0.1','localhost','::1') for h in hosts):
            raise RuntimeError('Local tests require both loopback emulators and a demo project')
        from google.auth.credentials import AnonymousCredentials
        credentials=AnonymousCredentials()
    elif project != 'alasdekaa-35fa0':
        raise RuntimeError('Unexpected Firebase project')
    return firebase_admin.initialize_app(credentials,options={'projectId':project})

def create_app():
    fb=initialize()
    db=firestore.client(fb)
    app=Flask(__name__)
    app.config['MAX_CONTENT_LENGTH']=16384
    def error(status,code,message):
        return jsonify(error={'status':code,'message':message}),status
    @app.post('/loyaltyAction')
    @app.post('/subscriptionAction')
    def handle():
        scheme,_,token=request.headers.get('Authorization','').partition(' ')
        if scheme.lower()!='bearer' or not token:
            return error(401,'UNAUTHENTICATED','سجل الدخول')
        try:
            uid=auth.verify_id_token(token,app=fb,check_revoked=True)['uid']
        except (auth.InvalidIdTokenError,auth.UserDisabledError,auth.UserNotFoundError,ValueError):
            return error(401,'UNAUTHENTICATED','سجل الدخول')
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or set(body)!={'data'} or not isinstance(body['data'],dict):
            return error(400,'INVALID_ARGUMENT','طلب غير صالح')
        try:
            if request.path=='/loyaltyAction':
                result=operate(db,uid,body['data'])
            else:
                result=command(db,uid,body['data'],fb)
            return jsonify(result=result)
        except PermissionError:
            return error(403,'PERMISSION_DENIED','لا توجد صلاحية')
        except (ValueError,TypeError,KeyError,AttributeError):
            return error(400,'FAILED_PRECONDITION','راجع حالة العملية والبيانات المطلوبة')
        except GoogleAPICallError:
            return error(503,'UNAVAILABLE','تعذر إكمال العملية الآن')
    return app

if __name__=='__main__':
    from waitress import serve
    serve(create_app(),host='127.0.0.1',port=int(os.getenv('PORT','8085')),max_request_body_size=16384)
