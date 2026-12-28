import {taipeiTime} from './presentation.js';
export function ratingLabel(value={}){if(value?.status==='withdrawn')return '已撤回'+(value.rating?'（原 '+value.rating+'）':'');return value?.rating||'未取得';}
export function publicationLabel(document,mode='automatic'){if(document.status==='withdrawn')return '已撤回，停止公開提供';if(document.actionKind==='withdraw'&&document.actionUnknown)return '撤回結果尚未確認';if(document.status==='failed')return '檢核未通過，未發布';if(document.status==='rejected')return '歷史人工退回';if(document.status==='superseded')return '歷史版本';if(['review_required','waiting_review'].includes(document.status))return mode==='manual'?'等待覆核（歷史流程）':'歷史流程待處理';if(document.status!=='published'){const active=document.job_status||document.job?.status;return active==='running'?'系統處理中':active==='queued'?'已排入系統工作':'尚未發布';}return document.publication?.kind==='automatic'?'系統自動發布':document.publication?.kind==='manual'?'歷史人工發布':'已發布';}
const present=value=>value!==null&&value!==undefined&&value!=='';
const outlookLabel=value=>value?('展望'+({stable:'穩定',positive:'正向',negative:'負向',developing:'發展中'}[value]||value)):'';
function sourceProductFacts(facts){
 const rows=[],add=(label,value)=>{if(present(value))rows.push([label,String(value)]);};
 add('發行人',facts.issuer_name);add('計價幣別',facts.currency);
 if(present(facts.coupon_rate_pct))add('票面利率',facts.coupon_rate_pct+'%');
 add('發行日',facts.issue_date);add('到期日',facts.maturity_date);
 const frequency=({annual:1,semiannual:2,quarterly:4,monthly:12}[facts.payment_frequency])??facts.payment_frequency;
 if(Number.isInteger(frequency)&&frequency>=1&&frequency<=366)add('付息頻率','每年'+frequency+'次'+({1:'（每年付息）',2:'（半年付息）',4:'（每季付息）',12:'（每月付息）'}[frequency]||''));
 add('計息基準',facts.day_count);add('償還順位',({'senior unsecured':'優先無擔保','senior secured':'優先有擔保',subordinated:'次順位'}[facts.seniority]||facts.seniority));
 if(typeof facts.callable==='boolean')add('含發行人贖回條款',facts.callable?'是':'否');
 add('保證人',facts.guarantor);
 const disclosure=facts.issuance_disclosures||{},dateKind={source_disclosure_date:'文件標示日',trade_date:'原文交易日'}[disclosure.as_of_kind];
 if(disclosure.disclosed_on)add('申報原文日期',disclosure.disclosed_on+(dateKind?'（'+dateKind+'）':''));
 for(const rating of Array.isArray(disclosure.issue_ratings)?disclosure.issue_ratings:[]){if(rating.rating)add((rating.nature==='expected'?'申報時預計債項評等：':'申報時債項評等：')+(rating.agency||''),[rating.rating,outlookLabel(rating.outlook)].filter(Boolean).join(' · '));}
 const offering=disclosure.offering_price;
 if(offering?.quote_type==='offering_price'&&present(offering.price_pct_of_par))add('發售價格（面額%）',offering.price_pct_of_par+'%'+(offering.currency?' '+offering.currency:'')+'（發售價，非即時行情）');
 for(const [field,label] of [['issue_rating','現行單券評等'],['issuer_rating','現行發行人評等']]){const rating=facts[field];if(rating?.rating||rating?.status==='withdrawn')add(label,[rating.agency,ratingLabel(rating),outlookLabel(rating.outlook)].filter(Boolean).join(' · '));}
 const market=facts.market;
 if(present(market?.price_per_100)){add('每百元面額參考價格',market.price_per_100);add('行情幣別',market.currency);add('報價類型',market.quote_type);if(market.as_of)add('行情時間',taipeiTime(market.as_of));}
 return rows;
}
export function productFacts(facts={},includeMarket=true,templateVersion){
 if(includeMarket&&['8','9','10'].includes(String(templateVersion)))return sourceProductFacts(facts);
 const rows=[];if(present(facts.currency))rows.push(['幣別',facts.currency]);if(present(facts.coupon_rate_pct))rows.push(['票面利率',facts.coupon_rate_pct+'%']);if(present(facts.maturity_date))rows.push(['到期日',facts.maturity_date]);
 for(const [field,label] of [['issue_rating','單券評等'],['issuer_rating','發行人評等']])if(facts[field]?.rating||facts[field]?.status==='withdrawn')rows.push([label,ratingLabel(facts[field])]);
 if(includeMarket&&present(facts.market?.price_per_100)){rows.push(['每百元參考價格',String(facts.market.price_per_100)]);if(facts.market.as_of)rows.push(['行情時間',taipeiTime(facts.market.as_of)]);}
 return rows;
}
export function screenSections(content={}){return Array.isArray(content.screen_summary)?content.screen_summary.filter(section=>section&&typeof section.text==='string'&&section.text.trim()):[];}
export function creationPayload(values,issuerMode){
 const get=key=>values[key]?.trim?.()??values[key];const optional=key=>get(key)||null;
 const body={bond_code:get('bond_code'),currency:get('currency'),coupon_type:'fixed',coupon_rate_pct:get('coupon_rate_pct'),issue_date:get('issue_date'),maturity_date:get('maturity_date'),reason:get('reason'),manual_evidence:get('manual_evidence'),effective_at:new Date(get('effective_at')+'+08:00').toISOString(),isin:optional('isin'),issue_market:optional('issue_market'),payment_frequency:get('payment_frequency')?Number(get('payment_frequency')):null,day_count:optional('day_count'),seniority:optional('seniority'),callable:get('callable')==='true'?true:get('callable')==='false'?false:null,guarantor:optional('guarantor')};
 return issuerMode==='existing'?{...body,issuer_id:get('issuer_id')}:{...body,issuer_code:get('issuer_code'),issuer_name:get('issuer_name'),issuer_country:get('issuer_country')};
}
export function validationErrorLabel(error){const section=error.section?error.section+'：':'';return error.code==='UNKNOWN_CITATION'?section+'系統未能將生成內容與已保存原文對應，尚未發布。可查看原文索引處理紀錄後重新產稿。':section+error.code;}

export function documentAvailabilityMessage(document){if(document.status==='withdrawn')return '這份說明書已撤回，已停止公開搜尋與下載。原文與歷史紀錄保留，可修正後明確重新產稿。';if(document.status==='failed')return '這份說明書未通過系統自動檢查，尚未發布。可查看失敗紀錄並以已保存原文重新處理。';if(document.status==='superseded')return '這是已失效的歷史版本，請取得新版說明書。';if(document.status==='rejected')return '這份歷史稿件已退回，請取得新版。';const jobStatus=document.job_status||document.job?.status;if(jobStatus==='running')return '系統正在處理這份說明書，可查看工作進度。';if(jobStatus==='queued')return '說明書工作已排隊，等待系統處理。';return '此版本目前尚未發布或不可使用，可查看系統處理狀態。';}

export function canReviewDocument(context,document,diff){return context?.document_publication_mode==='manual'&&['admin','reviewer'].includes(context.role)&&document?.manifest?.template_id!=='bond-product-factsheet'&&document?.status==='review_required'&&document.freshness==='fresh'&&diff?.documentId===document.id&&!diff.loading&&!diff.error;}

export function canWithdrawDocument(context,document){return context?.role==='admin'&&!!document?.id&&['published','superseded'].includes(document.status);}
export function withdrawalPayload(document,reason){
 const clean=(typeof reason==='string'?reason.trim():'')||'管理者下架';
 if(clean.length>1000)throw new Error('原因最多1000字。');
 if(!/^[0-9a-f]{64}$/i.test(document.manifest_hash||'')||!/^[0-9a-f]{64}$/i.test(document.content_hash||''))throw new Error('文件版本資訊不完整，請重新開啟文件後再撤回。');
 return {expected_manifest_hash:document.manifest_hash,expected_content_hash:document.content_hash,reason:clean};
}

export function canPublishDocument(context,document){
 if(context?.role!=='admin'||!document?.id||document.status==='published'||document.completeness?.complete===false||document.validation?.passed===false)return false;
 if(typeof document.publishable==='boolean')return document.publishable;
 return ['withdrawn','validated','draft','review_required','superseded'].includes(document.status)&&document.freshness==='fresh'&&document.validation?.passed===true&&document.completeness?.complete===true;
}
export function publicationPayload(document,action,reason){
 if(!['publish','withdraw'].includes(action))throw new Error('不支援的上下架操作。');
 return withdrawalPayload(document,(typeof reason==='string'?reason.trim():'')||(action==='publish'?'管理者上架':'管理者下架'));
}

export function canDownloadDocument(document,pendingWithdrawal=false){return !!document?.downloadable&&document.status!=='withdrawn'&&!pendingWithdrawal&&!document.actionUnknown&&!document.actionBusy;}
