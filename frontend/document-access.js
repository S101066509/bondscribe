// Product delivery is independent of chat routing, catalog pagination and jobs.
export async function resolveProduct(fetcher,bondId,options={}){
 const result=await fetcher('/bonds/'+encodeURIComponent(bondId)+'/document',options);
 if(result?.status!=='ready'||String(result.bond_id)!==String(bondId)||typeof result.document_id!=='string'||!result.document_id){
  throw Object.assign(new Error('文件與所選債券不一致，未開啟其他券的說明書。'),{code:'DOCUMENT_SCOPE_MISMATCH',status:409});
 }
 return result;
}
export function saveArtifact({blob,filename}){
 const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=filename;link.hidden=true;document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
