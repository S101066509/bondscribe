export const jobLabel=kind=>({automation:'抓取公司債券文件',automation_case:'重新解析已保存文件',document:'產生產品說明書',sync:'更新來源資料',sec:'匯入 SEC 文件',reindex:'建立檢索索引'}[kind]||'工作');
export const taipeiTime=value=>value?new Date(value).toLocaleString('zh-TW',{hour12:false,timeZone:'Asia/Taipei'})+' 台北（UTC+8）':'尚無紀錄';
export function workflowStatusLabel(status,mode='automatic'){if(['waiting_review','review_required'].includes(status))return mode==='manual'?'等待覆核':'歷史流程待處理';return {queued:'等待處理',running:'系統處理中',waiting_data:'等待資料',succeeded:'已完成',published:'已發布',failed:'系統處理失敗',rejected:'歷史退回',withdrawn:'已撤回',superseded:'已有新版',fresh:'資料有效',stale:'資料需更新',pending:'系統處理中',validated:'系統檢查完成'}[status]||status;}
export function workflowRoleLabel(role,mode='automatic'){return role==='reviewer'?(mode==='manual'?'覆核者':'檢視者'):role==='admin'?'管理者':'研究使用者';}
export function freshnessLabel(item){if(item.freshness==='fresh')return '資料有效';return {version_changed:'資料版本已變更',check_expired:'資料已過更新期限',source_unavailable:'必要來源待處理',original_input_required:'須補原始精度',data_missing:'必要資料不完整',withdrawn:'已撤回'}[item.freshness_reason]||'資料需更新';}
export function bondCheckDisplay(item,complete){if(complete?.complete===true&&item.freshness_reason==='data_missing'&&item.checked_at_by_group?.terms)return {label:'條款已核對（未接現行信評）',checkedAt:item.checked_at_by_group.terms};return {label:freshnessLabel(item),checkedAt:item.last_checked_at};}
export const factLabels={currency:'幣別',isin:'ISIN',coupon_rate_pct:'票面利率（%）',coupon_type:'票息種類',maturity_date:'到期日',issue_date:'發行日',day_count:'計息基準',payment_frequency:'每年付息次數',seniority:'清償順位',callable:'可提前贖回',guarantor:'保證人',agency:'評等機構',rating:'評等',scale:'尺度',price_per_100:'每百元價格',yield_pct:'殖利率（%）',as_of:'行情時間',issue_market:'發行市場'};
export function updateDetails(result={},bonds=[]){
 const groups={terms:'條款',issue_rating:'單券評等',issuer_rating:'發行人評等',market:'行情',sources:'原文'};
 const rows=[];const label=id=>bonds.find(b=>b.id===id)?.bond_code||id;
 for(const [id,values] of Object.entries(result.checked_by_bond||{}))if(values.length)rows.push(label(id)+' 系統已檢查：'+values.map(g=>groups[g]||g).join('、'));
 for(const [id,values] of Object.entries(result.missing_by_bond||{}))if(values.length)rows.push(label(id)+' 仍缺：'+values.map(g=>groups[g]||g).join('、'));
 if(typeof result.checked==='number')rows.push('已處理 '+result.checked+' 份原文，完成索引 '+(result.indexed||0)+' 份；主資料與評等的更新狀態另列。');
 else if(result.indexed===true)rows.push('原文已匯入並建立索引；主資料與評等的更新狀態另列。');
 if(result.next_step)rows.push(result.next_step);
 return rows;
}

export const factSourceJsonLabel=source=>source.evidence_notice?'展開當時已核對事實 JSON':'展開當時原始 JSON';

export function financialSourcePath(href){
 if(typeof href!=='string')return null;
 const match=href.match(/^\/api(?:\/public)?\/source-documents\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i);
 return match?'/source-documents/'+match[1]:null;
}
export function sourceDocumentView(data){
 if(!Array.isArray(data.pages))return data;
 return {title:data.title,content_hash:data.content_hash,text:data.pages.map(page=>[page.anchor,page.text].filter(value=>typeof value==='string'&&value).join('\n')).join('\n\n')};
}
export function financialQuoteView(item){
 if(!item||typeof item.quote!=='string'||!item.quote.trim())return null;
 let label,value;const field=item.field,v=item.value;
 const labels={payment_frequency:'付息頻率',day_count:'計息基準',seniority:'償還順位',callable:'含發行人贖回條款','issuance_disclosures.disclosed_on':'申報原文日期','issuance_disclosures.offering_price':'發售價格（面額%）'};
 const rating=typeof field==='string'&&field.match(/^issuance_disclosures\.issue_ratings\.(Moody's|S&P|Fitch)\.(expected|disclosed)$/);
 if(rating){
  label=(rating[2]==='expected'?'申報時預計債項評等：':'申報時債項評等：')+rating[1];
  const outlook={stable:'穩定',positive:'正向',negative:'負向',developing:'發展中'}[v?.outlook]||v?.outlook;
  value=[v?.rating,outlook?'展望'+outlook:'',v?.rating_effective_at?'評等生效日 '+v.rating_effective_at:''].filter(Boolean).join(' · ');
 }else if(labels[field]){
  label=labels[field];
  if(field==='callable')value=v===true?'是':v===false?'否':'尚無可用欄位資料';
  else if(field==='payment_frequency')value=v==null?'尚無可用欄位資料':'每年'+v+'次'+(Number(v)===2?'（半年付息）':'');
  else if(field==='issuance_disclosures.offering_price')value=v?.price_pct_of_par==null?'尚無可用欄位資料':v.price_pct_of_par+'%'+(v.currency?' '+v.currency:'')+'（發售價，非即時行情）';
  else value=typeof v==='string'?({'senior unsecured':'優先無擔保','senior secured':'優先有擔保',subordinated:'次順位'}[v]||v):'尚無可用欄位資料';
 }else return null;
 return {field,label,value,quote:item.quote,anchor:typeof item.anchor==='string'?item.anchor:'',href:financialSourcePath(item.source_href),hash:typeof item.raw_sha256==='string'&&/^[0-9a-f]{64}$/i.test(item.raw_sha256)?item.raw_sha256:''};
}
