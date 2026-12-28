/** One dependency-free site: public research at / and protected tools at /admin. */
import http from 'node:http';
import {readFile,stat} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
const surface=['admin','user'].includes(process.env.BOND_SURFACE)?process.env.BOND_SURFACE:'unified';
const port=Number(process.env.BOND_WEB_PORT||(surface==='admin'?3001:3000));
const host=process.env.BOND_WEB_HOST||'127.0.0.1';
if(!Number.isInteger(port)||port<1||port>65535)throw Error('Invalid website port');
const root=path.resolve(process.env.BOND_WEB_DIR||path.join(path.dirname(fileURLToPath(import.meta.url)),'../web'));
const api=new URL(process.env.BOND_API_URL||`http://127.0.0.1:${process.env.API_PORT||8010}`);
if(!['127.0.0.1','localhost','[::1]'].includes(api.hostname))throw Error('API proxy must be loopback');
const types={'.html':'text/html; charset=utf-8','.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8','.svg':'image/svg+xml','.ico':'image/x-icon'};
const bodyLimit=pathname=>{pathname=pathname.replace('/api/public/','/api/');return pathname==='/api/admin/automation/uploads'?20*1024*1024:pathname==='/api/auth/login'?4096:['/api/query','/api/chat/stream'].includes(pathname)?65536:32768;};
function readBoundedBody(req,limit){
  const declared=req.headers['content-length'];
  if(declared!==undefined&&(!/^\d+$/.test(declared)||Number(declared)>limit))return Promise.reject({status:Number(declared)>limit?413:400});
  return new Promise((resolve,reject)=>{
    const chunks=[];let size=0;
    const cleanup=()=>{req.off('data',data);req.off('end',end);req.off('error',error);};
    const error=()=>{cleanup();reject({status:400});};
    const data=chunk=>{size+=chunk.length;if(size>limit){req.pause();cleanup();reject({status:413});return;}chunks.push(chunk);};
    const end=()=>{cleanup();if(declared!==undefined&&Number(declared)!==size){reject({status:400});return;}resolve(Buffer.concat(chunks,size));};
    req.on('data',data);req.once('end',end);req.once('error',error);
  });
}
function rejectBody(req,res,status){
  // Send a complete error before closing a still-uploading connection. A short,
  // bounded drain avoids resetting finite chunked clients before they see 413.
  const payload=Buffer.from(JSON.stringify({code:status===413?'BODY_TOO_LARGE':'INVALID_BODY_LENGTH',message:'請求內容超過上限或長度不合法。'}));
  req.on('error',()=>{});
  res.writeHead(status,{'Content-Type':'application/json','Content-Length':payload.length,'Connection':'close'});
  res.write(payload);
  let remaining=65536,finished=false;
  const done=()=>{if(finished)return;finished=true;clearTimeout(timer);req.off('data',drain);req.off('end',done);res.end();};
  const drain=chunk=>{remaining-=chunk.length;if(remaining<=0)done();};
  const timer=setTimeout(done,250);timer.unref();
  req.on('data',drain);req.once('end',done);req.once('aborted',done);
  res.once('close',done);
  if(req.readableEnded)done();else req.resume();
}
const server=http.createServer(async(req,res)=>{
 try {
  res.setHeader('X-Content-Type-Options','nosniff');
  let url;
  try {
    if(!req.url?.startsWith('/')||req.url.startsWith('//')||req.url.includes('\\')||req.url.includes('#'))throw new URIError();
    decodeURIComponent(req.url);
    url=new URL(req.url,'http://localhost');
  } catch {
    res.writeHead(400,{'Content-Type':'text/plain; charset=utf-8'});res.end('無效的請求網址。');return;
  }
  if(url.pathname.startsWith('/api/')||url.pathname.startsWith('/health/')){
    let body;
    try{body=await readBoundedBody(req,bodyLimit(url.pathname));}catch(error){
      rejectBody(req,res,error.status||400);return;
    }
    const requestSurface=surface==='unified'?(url.pathname.startsWith('/api/public/')?'user':'admin'):surface;
    const target=http.request({hostname:api.hostname,port:api.port||80,path:req.url,method:req.method,headers:{...req.headers,host:api.host,'x-bond-surface':requestSurface}},incoming=>{incoming.on('error',()=>res.destroy());try{res.writeHead(incoming.statusCode,incoming.headers);incoming.pipe(res);}catch{incoming.destroy();res.destroy();}res.on('close',()=>incoming.destroy());});
    target.on('error',()=>{if(res.headersSent){res.destroy();return;}res.writeHead(502,{'Content-Type':'application/json'});res.end(JSON.stringify({code:'API_UNAVAILABLE',message:'應用服務尚未啟動，請稍後重試。'}));});req.on('error',()=>target.destroy());target.end(body);res.on('close',()=>target.destroy());return;
  }
  res.setHeader('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'");
  res.setHeader('X-Content-Type-Options','nosniff');res.setHeader('Cache-Control',url.pathname.includes('/assets/')?'public, max-age=31536000, immutable':'no-cache');
  if(url.pathname==='/surface.js'){res.setHeader('Content-Type','text/javascript');res.end(`window.BOND_SURFACE=${JSON.stringify(surface)};`);return;}
  try{
    const decoded=decodeURIComponent(url.pathname);let file=path.resolve(root,'.'+decoded);
    if(file!==root&&!file.startsWith(root+path.sep)){res.writeHead(403);res.end();return;}
    if(decoded==='/'||!(await stat(file).catch(()=>null))?.isFile())file=path.join(root,'index.html');
    res.setHeader('Content-Type',types[path.extname(file)]||'application/octet-stream');res.end(await readFile(file));
  }catch{res.writeHead(404);res.end('找不到介面檔案，請先完成建置。');}
 } catch {
   if(res.headersSent){res.destroy();return;}
   res.writeHead(500,{'Content-Type':'text/plain; charset=utf-8'});res.end('無法完成請求。');
 }
});
server.listen(port,host,()=>console.log(`BondScribe ${surface} http://${host}:${port}`));
