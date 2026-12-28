import React,{useEffect,useRef,useState} from 'react';
import {api,isCancelled,RequestOwner} from './client.js';
import {taipeiTime} from './presentation.js';

const rate=value=>value===null||value===undefined?'未確認':value+'%';
function CandidateActions({item,onOpen,onSelect}){
 const identifier=item.document_id||item.product?.document_id;
 return <div className="candidate-actions">{identifier&&<><button className="secondary" data-focus-key={'document-'+identifier} onClick={()=>onOpen?.(identifier)}>檢視摘要</button><a className="primary" href={'/api/public/documents/'+encodeURIComponent(identifier)+'/download?format=docx'}>下載完整說明書（DOCX）</a></>}<button className="text-btn" onClick={()=>onSelect(item)}>針對此券提問</button></div>;
}
export function CandidateChoices({items=[],selected,onSelect,onSource,onOpen}){
 return <ul className="candidate-list">{items.map(item=><li className={'candidate-row '+(selected===item.id?'is-selected':'')} key={item.id}>
  <div className="candidate-select">
   <span className="candidate-name">{item.issuer_name}{selected===item.id&&<span>已選取</span>}</span>
   <span className="candidate-terms"><strong>{item.currency||'幣別待補'}</strong><span>收錄票息 {rate(item.coupon_rate_pct)}</span><span>{item.maturity_date||'日期待補'} 到期</span></span>
   <small className="candidate-code">{item.bond_code}</small>
  </div>
  <CandidateActions item={item} onOpen={onOpen} onSelect={onSelect}/>
  <div className="candidate-foot"><span className={item.terms_fresh?'catalog-fresh':'catalog-stale'} title={'條款最近核對：'+taipeiTime(item.terms_checked_at)}>{item.terms_fresh?'條款已核對':'條款待重新核對'}</span>{item.source&&<button className="text-btn" onClick={()=>onSource(item.source)} aria-label={'查看 '+item.bond_code+' 的收錄來源'}>收錄來源 ↗</button>}</div>
 </li>)}</ul>;
}

export function CatalogChoices({result,pending=false,selected,onSelect,onSource,onBrowse,onNarrow,onOpen}){
 const groups=result.issuer_groups||[];
 return <section className="catalog-result" aria-label="債券搜尋結果">
  {groups.length>1&&<div className="issuer-choices" aria-label="依公司縮小範圍">{groups.map(group=><button key={group.name} disabled={pending} onClick={()=>onNarrow('請列出 '+group.name+' 的'+(result.catalog_filters?.currency||'')+'債券',{intent:'discover',catalog_filters:{...result.catalog_filters,issuer:group.name}})}><span>{group.name}</span><small>{group.count} 檔</small></button>)}</div>}
  <p className="catalog-notice">{result.catalog_notice}</p>
  <CandidateChoices items={result.candidates} selected={selected} onSelect={onSelect} onSource={onSource} onOpen={onOpen}/>
  <div className="catalog-result-footer"><small>預覽 {result.candidates?.length||0}／{result.catalog_total} 檔 · 清單時間 {taipeiTime(result.catalog_as_of)}</small><button className="text-btn" onClick={()=>onBrowse(result.catalog_filters)}>在債券列表瀏覽 →</button></div>
 </section>;
}

export function BondBrowser({initialFilters={},selected,onSelect,onSource,onOpen}){
 const [filters,setFilters]=useState(initialFilters),[page,setPage]=useState(1),[result,setResult]=useState(null),[loading,setLoading]=useState(true),[error,setError]=useState(''),[retry,setRetry]=useState(0);
 const owner=useRef(new RequestOwner());
 useEffect(()=>{
  const operation=owner.current.begin('catalog');setLoading(true);setError('');
  const timer=setTimeout(async()=>{
   try{const params=new URLSearchParams({page:String(page)});for(const [key,value] of Object.entries(filters))if(value)params.set(key,value);const data=await api('/bond-catalog?'+params,{signal:operation.signal});if(operation.current()){setResult(data);const pages=Math.max(1,Math.ceil(data.catalog_total/data.catalog_page_size));if(page>pages)setPage(1);}}
   catch(e){if(operation.current()&&!isCancelled(e)&&e.status!==401)setError(e.message);}
   finally{if(operation.current())setLoading(false);}
  },180);
  return()=>{clearTimeout(timer);owner.current.cancel();};
 },[JSON.stringify(filters),page,retry]);
 const change=(key,value)=>{setFilters(current=>({...current,[key]:value}));setPage(1);};
 const reset=()=>{setFilters({});setPage(1);};
 const total=result?.catalog_total||0,pages=Math.max(1,Math.ceil(total/(result?.catalog_page_size||20))),items=result?.candidates||[];
 return <section className="bond-browser" aria-label="債券列表瀏覽">
  <form className="catalog-filters" onSubmit={e=>e.preventDefault()}>
   <label>發行公司<input type="search" maxLength={120} value={filters.issuer||''} placeholder="例如 AVGO、博通、Apple 或 Alphabet" onChange={e=>change('issuer',e.target.value)}/></label>
   <label>幣別<select value={filters.currency||''} onChange={e=>change('currency',e.target.value)}><option value="">全部幣別</option>{['USD','EUR','TWD','GBP','CAD','JPY'].map(code=><option key={code}>{code}</option>)}</select></label>
   <label>到期日從<input type="date" value={filters.maturity_from||''} onChange={e=>change('maturity_from',e.target.value)}/></label>
   <label>到期日至<input type="date" value={filters.maturity_to||''} onChange={e=>change('maturity_to',e.target.value)}/></label>
   <button type="button" className="text-btn" onClick={reset}>清除條件</button>
  </form>
  {loading?<p className="catalog-loading" role="status">正在搜尋已上架債券…</p>:error?<div className="catalog-empty" role="alert"><p>{error}</p><button className="secondary" onClick={()=>setRetry(value=>value+1)}>重試搜尋</button></div>:<>
   <div className="section-head"><h2>找到 {total} 檔債券</h2><span className="muted">第 {page}／{pages} 頁</span></div>
   <p className="catalog-notice">{result?.catalog_notice}</p>
   {!items.length?<div className="catalog-empty"><h3>沒有符合條件的債券</h3><p>試著更換公司或幣別，或清除條件查看已收錄資料。</p><button className="secondary" onClick={reset}>查看全部債券</button></div>:<>
    <div className="catalog-desktop table-scroll"><table className="catalog-table"><thead><tr><th>發行人／債券代碼</th><th>幣別</th><th>收錄票息</th><th>到期日</th><th>條款核對</th><th>操作</th></tr></thead><tbody>{items.map(item=><tr key={item.id} className={selected===item.id?'is-selected':''}><td><strong>{item.issuer_name}</strong><small className="candidate-code">{item.bond_code}</small></td><td>{item.currency}</td><td>{rate(item.coupon_rate_pct)}</td><td>{item.maturity_date}</td><td><span className={item.terms_fresh?'catalog-fresh':'catalog-stale'}>{item.terms_fresh?'已核對':'待重新核對'}</span><small>{taipeiTime(item.terms_checked_at)}</small></td><td><CandidateActions item={item} onOpen={onOpen} onSelect={onSelect}/>{item.source&&<button className="text-btn" onClick={()=>onSource(item.source)}>收錄來源 ↗</button>}</td></tr>)}</tbody></table></div>
    <div className="catalog-mobile"><CandidateChoices items={items} selected={selected} onSelect={onSelect} onSource={onSource} onOpen={onOpen}/></div>
   </>}
   {total>0&&<nav className="catalog-pagination" aria-label="債券列表分頁"><button className="secondary" disabled={page<=1} onClick={()=>setPage(value=>value-1)}>上一頁</button><span>{(page-1)*result.catalog_page_size+1}–{Math.min(page*result.catalog_page_size,total)}／{total} 檔</span><button className="secondary" disabled={page>=pages} onClick={()=>setPage(value=>value+1)}>下一頁</button></nav>}
  </>}
 </section>;
}
