import React,{useEffect,useRef,useState} from 'react';
import {api,apiFile,isCancelled,RequestOwner} from './client.js';
import {resolveProduct,saveArtifact} from './document-access.js';

export function DocumentAccess({bondId,bondLabel,initial={},onOpen,onBrowse}){
 const owner=useRef(new RequestOwner()),[busy,setBusy]=useState(''),[error,setError]=useState(''),[notice,setNotice]=useState(''),[product,setProduct]=useState(initial);
 useEffect(()=>{owner.current.cancel();setBusy('');setError('');setNotice('');setProduct(initial);return()=>owner.current.cancel();},[bondId,initial.document_id,initial.status]);
 async function perform(action){
  if(busy||!bondId)return;const operation=owner.current.begin(bondId);setBusy(action);setError('');setNotice('');
  try{
   const current=await resolveProduct(api,bondId,{signal:operation.signal});if(!operation.current())return;setProduct(current);
   if(action==='view'){await onOpen(current.document_id);return;}
   if(action==='refresh'){setNotice('已找到目前上架的說明書，可直接查看或下載。');return;}
   const file=await apiFile('/documents/'+encodeURIComponent(current.document_id)+'/download?format='+action,{signal:operation.signal});
   if(!operation.current())return;saveArtifact(file);setNotice('已交給瀏覽器下載 '+file.filename+'。');
  }catch(e){if(operation.current()&&!isCancelled(e)&&e.status!==401){if(e.code==='PRODUCT_UNAVAILABLE'||e.status===404)setProduct({status:'unavailable'});setError(e.message);}}
  finally{if(operation.current())setBusy('');}
 }
 const ready=product.status==='ready'&&!!product.document_id&&!!bondId;
 return <section className='document-access' aria-label='這檔債券的說明書'>
  <p className='muted'>{bondLabel||initial.bond_code||'所選產品'}{ready?' · 已上架說明書':' · 目前沒有可交付的說明書'}</p>
  {!bondId&&<p role='status'>這則舊回覆未保存債券識別，請從已上架產品重新選擇。</p>}
  {ready?<div className='document-delivery-actions'><button className='secondary' disabled={!!busy} onClick={()=>perform('view')}>檢視摘要</button>{['docx','html','md'].map(format=><button className={format==='docx'?'primary':'secondary'} key={format} disabled={!!busy} onClick={()=>perform(format)}>{busy===format?'正在下載…':format==='docx'?'下載完整說明書（DOCX）':'下載完整 '+format.toUpperCase()}</button>)}</div>:bondId&&<button className='secondary' disabled={!!busy} onClick={()=>perform('refresh')}>{busy?'正在確認…':'重新查詢此券說明書'}</button>}
  {error&&<p role='alert' className='error-text'>{error}</p>}{notice&&<p role='status'>{notice}</p>}
  <button className='text-btn' onClick={onBrowse}>瀏覽已上架產品</button>
 </section>;
}
