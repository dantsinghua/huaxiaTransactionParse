"""Real Dify client. Original images are uploaded byte-for-byte."""
import hashlib
import http.client
import json
from pathlib import Path
import time
import urllib.request
import urllib.error
import uuid

class DifyContextClient:
    def __init__(self,base_url,key_file,timeout=120):
        self.base_url=base_url.rstrip('/');self.key=Path(key_file).read_text().strip();self.timeout=timeout
        if not self.key:raise ValueError('DIFY_KEY_EMPTY')

    def _request(self,route,data,content_type='application/json'):
        request=urllib.request.Request(self.base_url+route,data=data,headers={'Authorization':'Bearer '+self.key,'Content-Type':content_type})
        with urllib.request.urlopen(request,timeout=self.timeout) as r:return json.load(r)

    def upload(self,path):
        if isinstance(path,dict):
            raw=path['bytes']
            digest=hashlib.sha256(raw).hexdigest() if isinstance(raw,bytes) else None
            if not isinstance(raw,bytes) or digest!=path['sha256']:
                raise ValueError('UPLOAD_IMAGE_IDENTITY_MISMATCH')
        else:
            raw=Path(path).read_bytes()
            digest=hashlib.sha256(raw).hexdigest()
        if raw.startswith(b'\x89PNG\r\n\x1a\n'):ext,mime='png','image/png'
        elif raw.startswith(b'\xff\xd8\xff'):ext,mime='jpg','image/jpeg'
        elif raw[:4]==b'RIFF' and raw[8:12]==b'WEBP':ext,mime='webp','image/webp'
        elif raw[:6] in (b'GIF87a',b'GIF89a'):ext,mime='gif','image/gif'
        else:raise ValueError('ORIGINAL_IMAGE_FORMAT_UNSUPPORTED')
        boundary='hx-'+uuid.uuid4().hex
        header=(f'--{boundary}\r\nContent-Disposition: form-data; name="user"\r\n\r\nhuaxia-native-context\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="original.{ext}"\r\nContent-Type: {mime}\r\n\r\n').encode()
        response=self._request('/files/upload',header+raw+f'\r\n--{boundary}--\r\n'.encode(),'multipart/form-data; boundary='+boundary)
        return {'type':'image','transfer_method':'local_file','upload_file_id':response['id']}, {'sha256':digest,'bytes':len(raw),'resized':False}

    def parse(self,message,state=None,history=None,image_paths=None,master_data=None):
        started=time.monotonic();files=[];evidence=[]
        for path in image_paths or []:
            file,proof=self.upload(path);files.append(file);evidence.append(proof)
        inputs={'message_json':json.dumps(message,ensure_ascii=False),'state_json':json.dumps(state or {},ensure_ascii=False),
                'history_json':json.dumps(history or [],ensure_ascii=False),'images':files}
        if master_data is not None:inputs['master_data_json']=json.dumps(master_data,ensure_ascii=False)
        payload=json.dumps({'inputs':inputs,'response_mode':'blocking','user':'huaxia-native-context'},ensure_ascii=False).encode()
        attempts=[]
        for attempt in range(3):
            try:
                body=self._request('/workflows/run',payload);data=body.get('data',{})
                if data.get('status')!='succeeded':
                    raise DifyRunError(data.get('error') or 'WORKFLOW_NOT_SUCCEEDED',body.get('workflow_run_id'))
                attempts.append({'attempt':attempt+1,'status':'succeeded','workflow_run_id':body.get('workflow_run_id') or data.get('id')})
                break
            except (urllib.error.HTTPError,DifyRunError,TimeoutError,urllib.error.URLError,http.client.HTTPException,ConnectionError) as exc:
                transient=(
                    (isinstance(exc,urllib.error.HTTPError) and exc.code in (502,503,504))
                    or (isinstance(exc,urllib.error.URLError) and not isinstance(exc,urllib.error.HTTPError))
                    or isinstance(exc,(http.client.IncompleteRead,http.client.RemoteDisconnected,ConnectionError))
                    or (isinstance(exc,DifyRunError) and any(x in str(exc).lower() for x in ('upstream connection failed','502 bad gateway','503 service unavailable','504 gateway','response ended prematurely','incompleteread','incomplete read','connection reset','remote end closed')))
                )
                attempts.append({'attempt':attempt+1,'status':'failed','error_type':type(exc).__name__,'http_status':getattr(exc,'code',None),
                                 'workflow_run_id':getattr(exc,'run_id',None),'transient':transient,
                                 'server_outcome':'unknown' if isinstance(exc,(TimeoutError,urllib.error.URLError,http.client.HTTPException,ConnectionError)) and not isinstance(exc,urllib.error.HTTPError) else 'responded'})
                if not transient or attempt==2:
                    exc.attempts=list(attempts)
                    exc.elapsed_seconds=time.monotonic()-started
                    raise
                time.sleep(.2*(attempt+1))
        out=data['outputs'];result=json.loads(out['result_json']);result['state']=json.loads(out['state_json'])
        evidence={'workflow_run_id':body.get('workflow_run_id') or data.get('id'),'workflow_id':data.get('workflow_id'),
                  'workflow_status':data['status'],'dify_elapsed_seconds':data.get('elapsed_time'),'elapsed_seconds':time.monotonic()-started,
                  'created_at':data.get('created_at'),'finished_at':data.get('finished_at'),'images':evidence,'attempts':attempts}
        return result,evidence

class DifyRunError(RuntimeError):
    def __init__(self,message,run_id=None):super().__init__(message);self.run_id=run_id
