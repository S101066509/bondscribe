// Every request belongs to the current identity, including ignored-abort responses.
let identityVersion=0;
let apiRoot='/api';
export function setApiSurface(surface){
 if(!['public','admin'].includes(surface))throw new Error('不支援的服務入口。');
 apiRoot=surface==='public'?'/api/public':'/api';
}
const pending=new Set(),authListeners=new Set();
export const identityEpoch=()=>identityVersion;
export function invalidateIdentity(){identityVersion++;for(const c of pending)c.abort();pending.clear();}
export function onAuthFailure(listener){authListeners.add(listener);return ()=>authListeners.delete(listener);}
export const isCancelled=e=>e?.name==='AbortError';
const aborted=()=>new DOMException('請求已取消。','AbortError');
function lease(signal){
 const controller=new AbortController(),version=identityVersion;
 const cancel=()=>controller.abort();signal?.addEventListener('abort',cancel,{once:true});
 if(signal?.aborted)controller.abort();pending.add(controller);
 return {signal:controller.signal,check(){if(controller.signal.aborted||version!==identityVersion)throw aborted();},close(){pending.delete(controller);signal?.removeEventListener('abort',cancel);}};
}
function failure(data,status,headers){
 const error=Object.assign(new Error(data?.message||(status===403?'沒有執行此操作的權限。':'操作失敗，請重試。')),{code:data?.code||'HTTP_ERROR',status,details:data?.details||{},retryAfterSeconds:Number(headers?.get('Retry-After'))||null,discardAnswer:!!data?.discard_answer});
 if(status===401)for(const listener of authListeners)listener(error);
 return error;
}
const networkError=()=>Object.assign(new Error('連線失敗，結果可能尚未確認，請重試或查詢目前狀態。'),{code:'NETWORK_ERROR',status:0,details:{},uncertain:true});
async function responseData(res){try{return await res.json();}catch{throw Object.assign(new Error('服務回應無法讀取，請查詢目前狀態。'),{code:'INVALID_RESPONSE',status:res.status,details:{},uncertain:true});}}
export async function api(path,options={}){
 const request=lease(options.signal);
 try{
  request.check();let res;
  try{res=await fetch(apiRoot+path,{credentials:'same-origin',...options,signal:request.signal,headers:{'Content-Type':'application/json',...options.headers}});}catch(e){request.check();if(isCancelled(e))throw e;throw networkError();}
  request.check();const data=await responseData(res).catch(e=>{request.check();throw e;});request.check();
  if(!res.ok)throw failure(data,res.status,res.headers);
  return data;
 }finally{request.close();}
}
// Binary artifacts share JSON requests' identity, cancellation and error boundary.
export async function apiFile(path,options={}){
 const request=lease(options.signal);let reader,complete=false;
 const invalid=()=>Object.assign(new Error('服務未回傳可下載的文件，請重新查詢此券。'),{code:'INVALID_FILE_RESPONSE',status:502});
 const tooLarge=()=>Object.assign(new Error('文件超過可下載大小，請聯絡管理者。'),{code:'FILE_TOO_LARGE',status:413});
 try{
  request.check();let res;
  try{res=await fetch(apiRoot+path,{credentials:'same-origin',signal:request.signal});}catch(e){request.check();if(isCancelled(e))throw e;throw networkError();}
  request.check();if(!res.ok){const data=await responseData(res);request.check();throw failure(data,res.status,res.headers);}
  const type=(res.headers.get('Content-Type')||'').split(';')[0].toLowerCase();
  if(!['application/vnd.openxmlformats-officedocument.wordprocessingml.document','application/octet-stream','text/html','text/plain','text/markdown'].includes(type))throw invalid();
  const max=20*1024*1024;if(Number(res.headers.get('Content-Length'))>max)throw tooLarge();
  const disposition=res.headers.get('Content-Disposition')||'';let filename;
  const encoded=disposition.match(/filename\*=UTF-8''([^;]+)/i),plain=disposition.match(/filename="([^"]+)"|filename=([^;]+)/i);
  try{filename=encoded?decodeURIComponent(encoded[1]):plain?.[1]||plain?.[2]?.trim();}catch{throw invalid();}
  if(!filename)throw invalid();filename=filename.replace(/[\\/\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]/g,'-');
  const chunks=[];let bytes=0;reader=res.body?.getReader();if(!reader)throw invalid();
  while(true){const item=await reader.read();request.check();if(item.done)break;bytes+=item.value.byteLength;if(bytes>max)throw tooLarge();chunks.push(item.value);}
  request.check();if(!bytes)throw invalid();complete=true;return {blob:new Blob(chunks,{type}),filename};
 }finally{if(reader){if(!complete)await reader.cancel().catch(()=>{});reader.releaseLock();}request.close();}
}
export class SSEDecoder{
 constructor(onEvent){this.buffer='';this.onEvent=onEvent;}
 push(text){this.buffer+=text.replaceAll('\r\n','\n');let i;while((i=this.buffer.indexOf('\n\n'))>=0){const block=this.buffer.slice(0,i);this.buffer=this.buffer.slice(i+2);const raw=block.split('\n').filter(s=>s.startsWith('data:')).map(s=>s.slice(5).trimStart()).join('\n');if(raw)this.onEvent(JSON.parse(raw));}}
}
export async function streamChat(body,signal,onEvent){
 const request=lease(signal);let reader,complete=false;
 try{
  request.check();let res;
  try{res=await fetch(apiRoot+'/chat/stream',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-Request-ID':body.request_id},body:JSON.stringify(body),signal:request.signal});}catch(e){request.check();if(isCancelled(e))throw e;throw networkError();}
  request.check();if(!res.ok){const data=await responseData(res).catch(e=>{request.check();throw e;});request.check();throw failure(data,res.status,res.headers);}
  const decoder=new TextDecoder(),parser=new SSEDecoder(e=>{request.check();if(e.event==='error')throw failure(e,e.status||(e.code==='UNAUTHORIZED'?401:e.code==='FORBIDDEN'?403:422));onEvent(e);});
  reader=res.body.getReader();
  while(true){const {value,done}=await reader.read();request.check();if(done)break;parser.push(decoder.decode(value,{stream:true}));}
  parser.push(decoder.decode());complete=true;
 }finally{if(reader){if(!complete)await reader.cancel().catch(()=>{});reader.releaseLock();}request.close();}
}
export function answerStatus(message){
 if(message.partial)return '生成中・尚未驗證';if(message.incomplete)return '未完成';
 if(message.intent==='discover')return message.catalog_total?'可選擇債券':'未找到符合條件';
 if(message.status==='needs_data')return message.handling?.state==='needs_document'&&message.handling.needs_document===true?'待補資料':'目前無可用答案';
 const labels={needs_selection:'請選擇標的',needs_clarification:'請補充問題',pending:'等待處理'};
 if(labels[message.status])return labels[message.status];if(message.intent==='help')return '功能說明';return message.cache_hit?'已驗證 · 重用答案':'已完成';
}
// Scope changes are independent of an in-flight chat's ownership.
export class SelectionScope{
 constructor(){this.version=0;this.id='';}
 select(id){this.id=id;this.version++;}
 capture(){return this.version;}
 afterResult(version,result){if(version!==this.version)return undefined;if(result.intent==='discover')return '';return result.bond_id||undefined;}
}
export function interruptedMessage(message,error){return {...message,content:error.discardAnswer?'':message.content,citations:error.discardAnswer?[]:message.citations,partial:false,incomplete:true,error:error.message};}

// A dialog/history/chat selection owns every asynchronous result in that operation.
export class RequestOwner{
 constructor(){this.version=0;this.active=null;}
 cancel(){this.version++;this.active?.controller.abort();this.active=null;}
 begin(key){
  this.cancel();const version=this.version,epoch=identityVersion,controller=new AbortController();
  const operation={key,controller,signal:controller.signal,current:()=>this.version===version&&identityVersion===epoch};
  this.active=operation;return operation;
 }
}

// Only acknowledgements or an explicit new operation release an idempotency key.
export class OperationBook{
 constructor(storage){this.storage=storage;this.owner=null;this.items=Object.create(null);}
 static object(value){return value!==null&&typeof value==='object'&&!Array.isArray(value)&&Object.getPrototypeOf(value)===Object.prototype;}
 static value(value,depth=0,budget={nodes:0}){
  if(++budget.nodes>4096||depth>12)return false;
  if(value===null||typeof value==='boolean'||typeof value==='number'&&Number.isFinite(value))return true;
  if(typeof value==='string')return value.length<=24000;
  if(Array.isArray(value))return value.length<=256&&value.every(item=>OperationBook.value(item,depth+1,budget));
  if(!OperationBook.object(value))return false;
  const entries=Object.entries(value);return entries.length<=128&&entries.every(([key,item])=>key.length<=256&&!['__proto__','constructor','prototype'].includes(key)&&OperationBook.value(item,depth+1,budget));
 }
 static entry(item){
  if(!OperationBook.object(item)||typeof item.signature!=='string'||item.signature.length>32768||!OperationBook.object(item.body)||!OperationBook.value(item.body))return false;
  const idField=Object.hasOwn(item.body,'decision_id')?'decision_id':'request_id';
  if(typeof item.body[idField]!=='string'||!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(item.body[idField]))return false;
  const original={...item.body};delete original[idField];return JSON.stringify(original)===item.signature&&JSON.stringify(item.body).length<=32768;
 }
 static decode(raw){
  if(raw===null||raw===undefined)return Object.create(null);
  if(typeof raw!=='string'||raw.length>2*1024*1024)throw Error('INVALID_OPERATION_STORAGE');
  const value=JSON.parse(raw);if(!OperationBook.object(value)||Object.keys(value).length>64)throw Error('INVALID_OPERATION_STORAGE');
  const entries=Object.entries(value);if(entries.some(([key,item])=>key.length>512||!key.startsWith('/')||/[\x00-\x1f]/.test(key)||!OperationBook.entry(item)))throw Error('INVALID_OPERATION_STORAGE');
  return Object.assign(Object.create(null),value);
 }
 use(owner){
  if(owner===this.owner)return;
  if(owner===null||typeof owner!=='string'||!owner||owner.length>256){this.clear();return;}
  let previous;try{previous=this.storage?.getItem('bondscribe-operation-owner');}catch{}
  for(const old of new Set([this.owner,previous]))if(typeof old==='string'&&old&&old!==owner)try{this.storage?.removeItem('bondscribe-operations:'+old);}catch{}
  this.owner=owner;this.items=Object.create(null);
  try{this.storage?.setItem('bondscribe-operation-owner',owner);}catch{}
  try{this.items=OperationBook.decode(this.storage?.getItem('bondscribe-operations:'+owner));}catch{try{this.storage?.removeItem('bondscribe-operations:'+owner);}catch{}}
 }
 save(){try{if(this.owner)this.storage?.setItem('bondscribe-operations:'+this.owner,JSON.stringify(this.items));}catch{}}
 pending(key){return Object.hasOwn(this.items,key)?structuredClone(this.items[key].body):null;}
 prepare(key,payload,idField){
  const body=structuredClone(payload);if(!OperationBook.object(body))throw new Error('操作內容格式不正確。');delete body[idField];const signature=JSON.stringify(body),old=this.items[key];
  if(old){if(old.signature!==signature)throw new Error('上次操作結果未確認，請重送原操作或明確開始另一輪操作。');return structuredClone(old.body);}
  if(Object.keys(this.items).length>=64)throw new Error('尚有太多未確認操作，請先核對其結果。');
  const entry={signature,body:{...body,[idField]:crypto.randomUUID()}};
  if(typeof key!=='string'||!key.startsWith('/')||key.length>512||!OperationBook.entry(entry))throw new Error('操作內容超過暫存上限，請減少內容後重試。');
  const candidate={...this.items,[key]:entry};if(JSON.stringify(candidate).length>2*1024*1024)throw new Error('尚有太多未確認操作，請先核對其結果。');
  this.items[key]=entry;this.save();return this.pending(key);
 }
 ack(key){delete this.items[key];this.save();}
 clear(){
  let previous;try{previous=this.storage?.getItem('bondscribe-operation-owner');}catch{}
  for(const owner of new Set([this.owner,previous]))if(typeof owner==='string'&&owner)try{this.storage?.removeItem('bondscribe-operations:'+owner);}catch{}
  try{this.storage?.removeItem('bondscribe-operation-owner');}catch{}
  this.items=Object.create(null);this.owner=null;
 }
}

export class DomainRefresh{
 constructor(){this.entries=new Map();}
 clear(){for(const item of this.entries.values())item.owner.cancel();this.entries.clear();}
 run(key,fetcher,apply,onError,minInterval=0,force=false){
  let entry=this.entries.get(key);if(!entry){entry={owner:new RequestOwner(),started:-Infinity,promise:null};this.entries.set(key,entry);}
  if(!force&&entry.promise)return entry.promise;
  if(!force&&Date.now()-entry.started<minInterval)return Promise.resolve();
  const operation=entry.owner.begin(key);entry.started=Date.now();
  const promise=(async()=>{try{const value=await fetcher(operation.signal);if(operation.current())apply(value);}catch(e){if(operation.current()&&!isCancelled(e)&&e.status!==401)onError(e);}finally{if(entry.promise===promise)entry.promise=null;}})();
  entry.promise=promise;return promise;
 }
}
