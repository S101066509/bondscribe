import {api,identityEpoch} from './client.js';

// Administrative collection only. A failed or interrupted page never replaces
// the last complete collection held by DomainRefresh.
export async function loadAdminBonds(signal,fetchPage=api,maxPages=1000){
 const epoch=identityEpoch(),items=[];
 const check=()=>{if(signal?.aborted||epoch!==identityEpoch())throw new DOMException('請求已取消。','AbortError');};
 for(let page=0;page<maxPages;page++){
  check();
  const batch=await fetchPage('/bonds?offset='+items.length+'&limit=100',{signal});
  check();
  if(!Array.isArray(batch)||batch.length>100)throw new Error('債券清單回應無法讀取，請重試。');
  items.push(...batch);
  if(batch.length<100)return items;
 }
 throw new Error('債券清單超過分頁上限，請聯絡管理者。原清單仍保留。');
}
