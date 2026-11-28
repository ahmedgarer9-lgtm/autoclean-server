"""Render-compatible entry point. The default is a credential-free routing preview."""
import os
from flask import Flask, jsonify
from waitress import serve

def application():
    mode=os.environ.get('AUTOCLEAN_MODE','preview')
    if mode=='preview':
        app=Flask(__name__)
        @app.post('/subscriptionAction')
        def pending():
            return jsonify(error={'status':'UNAVAILABLE','message':'Firebase is not connected in preview mode'}),503
    elif mode=='connected':
        from service import create_app
        app=create_app()
    else:
        raise RuntimeError('AUTOCLEAN_MODE must be preview or connected')
    @app.get('/healthz')
    def health():
        return jsonify(ok=True,mode=mode)
    return app

if __name__=='__main__':
    serve(application(),host=os.getenv('AUTOCLEAN_BIND','0.0.0.0'),
          port=int(os.getenv('PORT','10000')),threads=4,max_request_body_size=16384)
