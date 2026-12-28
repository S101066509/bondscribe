import React,{useEffect,useRef,useState} from 'react';
import {api,isCancelled,RequestOwner} from './client.js';

const names={archive:'封存',restore:'還原',delete:'刪除'};

export function HistoryRows({items=[],currentId,mode='active',busy=false,onOpen,onAction}){
 if(!items.length)return <p className="history-empty">{mode==='archived'?'尚無已封存對話。封存後可在這裡還原。':'提問後，可從這裡繼續本次對話。'}</p>;
 return items.map(item=><div key={item.id} className={'history-row'+(currentId===item.id?' active':'')}>
  <button className="history" aria-current={currentId===item.id?true:undefined} disabled={busy} onClick={()=>onOpen(item.id)} title={item.title}>{item.title}</button>
  <details className="history-menu" onKeyDown={event=>{if(event.key==='Escape'){event.preventDefault();event.stopPropagation();event.currentTarget.open=false;event.currentTarget.querySelector('summary')?.focus();}}}>
   <summary aria-label={'對話操作：'+item.title}>⋯</summary>
   <div className="history-menu-items">{[mode==='archived'?'restore':'archive','delete'].map(action=><button key={action} disabled={busy} onClick={event=>{const menu=event.currentTarget.closest('details');menu.open=false;menu.querySelector('summary')?.focus();onAction({...item,action});}}>{names[action]}對話</button>)}</div>
  </details>
 </div>);
}

export function ConversationActionContent({target,pending=false,error='',onSubmit,onClose}){
 const action=target.action,label=names[action];
 return <form onSubmit={event=>{event.preventDefault();onSubmit(target);}}>
  <h2>{label}對話</h2><p className="conversation-title">{target.title}</p>
  <p>{action==='delete'?'刪除後無法從對話紀錄還原。此操作只影響這筆對話，債券原始來源與產品說明書會保留。':action==='restore'?'還原後，對話會回到最近對話，可以繼續提問。':'封存後會移至「已封存」，仍可查閱，之後可以還原。'}</p>
  {error&&<p role="alert" className="error-text">{error}</p>}
  <div className="form-footer"><button type="button" className="secondary" onClick={onClose}>取消</button><button type="submit" className="primary" disabled={pending}>{pending?'正在'+label+'…':label+'對話'}</button></div>
 </form>;
}

function ActionDialog({target,pending,error,onClose,onSubmit}){
 const ref=useRef(null);
 useEffect(()=>{const previous=document.activeElement,el=ref.current;el.showModal();return()=>{if(el.open)el.close();if(previous?.isConnected&&previous.getClientRects().length)previous.focus({preventScroll:true});else document.querySelector('.new-chat')?.focus({preventScroll:true});};},[]);
 return <dialog ref={ref} aria-label={names[target.action]+'對話'} className="conversation-dialog" onCancel={event=>{event.preventDefault();onClose();}}>
  <button type="button" className="icon-btn dialog-close" aria-label="關閉對話操作" onClick={onClose}>×</button>
  <ConversationActionContent target={target} pending={pending} error={error} onClose={onClose} onSubmit={onSubmit}/>
 </dialog>;
}

export function ConversationHistory({items=[],currentId,busy=false,loading=false,error='',anonymous=false,onOpen,onChanged,onRefresh}){
 const [mode,setMode]=useState('active'),[archived,setArchived]=useState([]),[listLoading,setListLoading]=useState(false),[listError,setListError]=useState('');
 const [target,setTarget]=useState(null),[pending,setPending]=useState(false),[actionError,setActionError]=useState(''),[failed,setFailed]=useState(null);
 const listOwner=useRef(new RequestOwner()),actionOwner=useRef(new RequestOwner());
 useEffect(()=>()=>{listOwner.current.cancel();actionOwner.current.cancel();},[]);
 async function loadArchived(){const operation=listOwner.current.begin('archived');setListLoading(true);setListError('');try{const data=await api('/conversations?archived=true',{signal:operation.signal});if(operation.current())setArchived(data);}catch(e){if(operation.current()&&!isCancelled(e)&&e.status!==401)setListError(e.message);}finally{if(operation.current())setListLoading(false);}}
 useEffect(()=>{if(mode==='archived')loadArchived();else{listOwner.current.cancel();setListLoading(false);setListError('');}},[mode,items]);
 function openAction(value){setTarget(value);setActionError('');setFailed(null);}
 async function submit(value){
  if(pending)return;const operation=actionOwner.current.begin(value.id);setPending(true);setActionError('');
  try{
   const path='/conversations/'+encodeURIComponent(value.id),options=value.action==='delete'?{method:'DELETE'}:{method:'PUT',body:JSON.stringify({archived:value.action==='archive'})};
   await api(path+(value.action==='delete'?'':'/archive'),{...options,signal:operation.signal});
   if(!operation.current())return;
   listOwner.current.cancel();setListLoading(false);setArchived(rows=>rows.filter(row=>row.id!==value.id));setTarget(null);setFailed(null);onChanged(value,value.action);
  }catch(e){if(operation.current()&&!isCancelled(e)&&e.status!==401){setActionError(e.message);setFailed(value);}}
  finally{if(operation.current())setPending(false);}
 }
 const visibleError=mode==='archived'?listError:error;
 return <section className="conversation-history" aria-label="對話紀錄">
  <div className="history-heading">{anonymous?'本次瀏覽對話':'對話紀錄'}</div>
  <div className="history-tabs" aria-label="對話分類"><button type="button" aria-pressed={mode==='active'} disabled={pending} onClick={()=>setMode('active')}>最近對話</button><button type="button" aria-pressed={mode==='archived'} disabled={pending} onClick={()=>setMode('archived')}>已封存</button></div>
  {(loading&&mode==='active'||listLoading)&&<p className="history-feedback" role="status">正在載入對話…</p>}
  {visibleError&&<div className="history-feedback error-text" role="alert">{visibleError}<button className="text-btn" onClick={mode==='archived'?loadArchived:onRefresh}>重新載入對話</button></div>}
  {!target&&actionError&&<div className="history-feedback error-text" role="alert">{actionError}{failed&&<button className="text-btn" onClick={()=>setTarget(failed)}>重試原操作</button>}</div>}
  <div className="history-list">{!((mode==='archived'?listLoading:loading)&&!(mode==='archived'?archived:items).length)&&<HistoryRows items={mode==='archived'?archived:items} currentId={currentId} mode={mode} busy={busy||pending} onOpen={onOpen} onAction={openAction}/>}</div>
  {target&&<ActionDialog key={target.id+target.action} target={target} pending={pending} error={actionError} onClose={()=>setTarget(null)} onSubmit={submit}/>}</section>;
}
