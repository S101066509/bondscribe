import {api} from './client.js';
// Empty input browses already-published output; semantic search requires a query.
export async function loadReports(query,options={}){
 const q=query.trim();
 if(!q){const items=await api('/documents',options);if(!Array.isArray(items))throw new Error('說明書清單格式無法讀取。');return {items,total:items.length};}
 const result=await api('/reports/search?'+new URLSearchParams({q}),options);
 if(!Array.isArray(result.items))throw new Error('搜尋結果格式無法讀取。');return result;
}
export function reportItem(item,bonds=[]){
 const facts=bonds.find(b=>b.id===item.bond_id)?.facts||{};
 return {...item,document_id:item.document_id||item.id,issuer_name:item.issuer_name||facts.issuer_name||item.bond_code||item.title,currency:item.currency||facts.currency,maturity_date:item.maturity_date||facts.maturity_date,coupon_rate_pct:item.coupon_rate_pct??facts.coupon_rate_pct};
}
