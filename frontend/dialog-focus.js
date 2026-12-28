export function trapDialogFocus(event,dialog){
 if(event.key!=='Tab')return;
 const actions=Array.from(dialog.querySelectorAll('button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled),summary,[tabindex]:not([tabindex="-1"])')).filter(element=>element.getClientRects().length&&!element.closest('[inert]'));
 if(!actions.length){event.preventDefault();dialog.focus();return;}
 const first=actions[0],last=actions.at(-1),active=dialog.ownerDocument.activeElement;
 if(!dialog.contains(active)||(event.shiftKey&&active===first)||(!event.shiftKey&&active===last)){
  event.preventDefault();(event.shiftKey?last:first).focus();
 }
}
export function restoreDialogFocus(previous,root=document){
 if(previous?.isConnected&&previous.getClientRects().length){previous.focus({preventScroll:true});return;}
 const visible=Array.from(root.querySelectorAll('button:not(:disabled),a[href],input:not(:disabled),select:not(:disabled),textarea:not(:disabled)')).filter(element=>element.getClientRects().length);
 const key=previous?.getAttribute('data-focus-key'),matching=key?visible.find(element=>element.getAttribute('data-focus-key')===key):null;
 (matching||visible[0])?.focus({preventScroll:true});
}
