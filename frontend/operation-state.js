// Historical transport state is not a request for a person to supply the same file.
const handlingStates=new Set(['completed','partial_complete','needs_document','processing_failed','unsupported','waiting_issue','metadata_required','source_stopped','generation_failed','withdrawn','waiting_source_update','unknown']);
const count=value=>Number.isInteger(value)&&value>=0?value:0;
export function caseHandling(item={}){
 const h=item.handling,known=h&&typeof h==='object'&&handlingStates.has(h.state)&&h.state!=='unknown';
 if(!known)return {state:'unknown',stage:'unknown',has_original:!!item.raw_record_id,needs_document:false,can_upload:false,can_reprocess:false,can_refetch:false,can_exclude:false,imported_count:0,skipped_count:0,unresolved_count:0,message:'這筆歷史紀錄尚未提供目前的處理分類。',next_step:'可查看已保存原文與處理紀錄；不會要求重傳相同文件。',needs_attention:!['collected','supporting','resolved','excluded','succeeded'].includes(item.status)};
 const imported=count(h.imported_count);
 return {...h,has_original:h.has_original===true,needs_document:h.needs_document===true,can_upload:h.can_upload===true&&h.needs_document===true,can_reprocess:h.can_reprocess===true,can_refetch:h.can_refetch===true,can_exclude:h.can_exclude===true&&imported===0,imported_count:imported,skipped_count:count(h.skipped_count),unresolved_count:count(h.unresolved_count),message:typeof h.message==='string'?h.message:'尚無處理說明。',next_step:typeof h.next_step==='string'?h.next_step:'可查看目前的處理紀錄。',needs_attention:h.needs_attention===true};
}
export function caseNeedsAttention(item){return caseHandling(item).needs_attention;}
export function jobNeedsAttention(item){
 if(!['failed','waiting_data'].includes(item.status))return false;
 return !['resolved','historical'].includes(item.resolution?.state);
}

const guidanceGroups=[
 [['NO_SUPPORTED_TERMS_FOUND'], '原文已保存，系統未能解析出本版可處理的債券定價條款。', '重新處理已保存原文並查看解析紀錄；不需重傳相同文件。'],
 [['ISSUANCE_EVIDENCE_REQUIRED'], '已有定價資訊，仍缺實際發行或交割的佐證。', '缺少同券發行公告或交割文件時，使用項目列出的缺件入口。'],
 [['FUTURE_ISSUANCE'], '目前文件的預定發行日尚未到達。', '等待發行資料更新；背景系統會依來源排程重新取得。'],
 [['COMPANY_MAPPING_REQUIRED','COMPANY_MAPPING_MISMATCH','SOURCE_MAPPING_REQUIRED','ISSUER_COUNTRY_REQUIRED','ISSUER_CHANGED','INVALID_CIK'], '系統尚未完成文件與公司的對應。', '查看公司目標與處理紀錄，再重新處理已保存文件。'],
 [['AMBIGUOUS_BOND_MAPPING','AMBIGUOUS_TERMS'], '原文已保存，系統尚未完成多組債券條款的對應。', '重新處理已保存原文並查看券別解析紀錄；不需重傳相同文件。'],
 [['FACT_CONFLICT','CONTENT_MISMATCH','MARKET_CONFLICT','MARKET_SOURCE_CONFLICT'], '新文件與目前保存的條款或資料有衝突，系統未自動覆寫。', '比較原文與債券資料；確認正確值後，在該券的更正資料操作中附上原因與證據。'],
 [['SOURCE_POLICY_REQUIRED','SOURCE_QUARANTINED','REQUIRED_SOURCE_UNAVAILABLE','REPLACEMENT_REQUIRED'], '來源目前無法用於系統處理，可能有解析失敗或來源使用狀態限制。', '查看來源的處理原因與使用狀態；系統不會自行解除既有停用或隔離決定。'],
 [['SOURCE_DISABLED','TARGET_EXCLUDED'], '來源或公司目標目前未啟用，背景工作已停止。', '檢查系統設定與公司目標，確認後啟用或恢復追蹤，再重新執行。'],
 [['CASE_EXCLUDED'], '此案件已由管理者明確排除。', '原始檔與排除決定仍會保留；若需重新納入，請由管理者核對並明確建立新的匯入。'],
 [['SOURCE_UNAVAILABLE','SOURCE_RATE_LIMITED','SOURCE_FETCH_FAILED','NETWORK_ERROR','SOURCE_RECHECK_REQUIRED'], '來源暫時拒絕存取，或文件下載未完成。', '依更新額度稍後重試；若持續失敗，檢查來源存取設定與官方文件網址。'],
 [['SOURCE_URL_BLOCKED','SOURCE_REDIRECT_LIMIT'], '文件網址或轉址不符合來源的存取限制。', '核對官方來源網址後重新提交；不要改用未授權網址繞過限制。'],
 [['UNSUPPORTED_PRODUCT'], '本版略過尚未支援的券種。', '原檔保留；同份申報內已收錄的固定利率美元／歐元債券仍會繼續自動更新。'],
 [['UNSUPPORTED_MEDIA_TYPE','DOCUMENT_PARSE_FAILED','EMPTY_DOCUMENT','NEEDS_OCR'], '文件格式或可辨識文字不足，尚未完成解析。', '補入含文字的 PDF、HTML 或純文字原檔；掃描影像請先提供可辨識的文字版本。'],
 [['SOURCE_TOO_LARGE','SOURCE_BUDGET_EXCEEDED','CONTEXT_BUDGET_EXCEEDED','ATTACHMENT_BUDGET','EMBEDDING_INPUT_TOO_LONG'], '文件大小、篇幅或處理量超過本版上限。', '查看系統限制與處理紀錄；必要內容不會被無聲截斷，也不會要求重傳同一份檔案。'],
 [['DISCOVERY_BYTES_BUDGET','DISCOVERY_REQUEST_BUDGET'], '本輪公司探索的請求或下載量已達上限。', '縮小公司或年份範圍，依共同更新額度分批重試；原已保存的證據會保留。'],
 [['TERMS_RECHECK_REQUIRED','STALE_TERMS_RECHECK','ORIGINAL_INPUT_REQUIRED','FACT_VERSION_UNCONFIRMED'], '目前條款或資料版本尚無足夠的來源紀錄支持更新。', '查看來源更新與系統處理狀態；只有明確列出的缺少文件才需要額外提供。'],
 [['MODEL_SCHEMA_FAILED','MODEL_OUTPUT_INCOMPLETE','OUTPUT_INCOMPLETE'], 'AI 輸出未通過格式或完整性檢核。', '可重新產生 AI 說明書；若持續失敗，請檢查模型設定及工作紀錄。'],
 [['MODEL_UNAVAILABLE','MODEL_CONFIG_INVALID','JOB_MODEL_MODE_MISMATCH','JOB_MODEL_CONFIG_MISMATCH'], '目前 AI 服務無法使用，或模型設定與工作不一致。', '確認本機模型與工作設定後，再重試原工作；不要自動切換模型或雲端。'],
 [['VALIDATION_FAILED','UNSUPPORTED_CLAIM','UNKNOWN_CITATION','UNBOUND_FACT_VALUE','FACT_BINDING_MISMATCH'], '生成內容未通過系統自動檢查，尚未發布。', '查看失敗紀錄並重新產生說明書；系統使用已保存原文，未通過的內容不會發布。'],
];
export function operationGuidance(code){
 const item=guidanceGroups.find(([codes])=>codes.includes(code));
 return item?{reason:item[1],nextStep:item[2]}:{reason:'這個項目的原因尚需確認。',nextStep:'需查看原始檔或紀錄確認。'};
}
export const isModelOutputFailure=code=>['MODEL_SCHEMA_FAILED','MODEL_OUTPUT_INCOMPLETE','OUTPUT_INCOMPLETE','VALIDATION_FAILED','UNKNOWN_CITATION','UNSUPPORTED_CLAIM','UNBOUND_FACT_VALUE','FACT_BINDING_MISMATCH'].includes(code);
export function jobFailureNextStep(job){
 const projected=job.resolution?.handling?.next_step;
 if(typeof projected==='string'&&projected.trim())return projected;
 const code=job.result?.error_code;
 if(isModelOutputFailure(code))return operationGuidance(code).nextStep;
 return job.result?.retryable?'暫時的技術錯誤，可重試同一工作。':operationGuidance(code).nextStep;
}
