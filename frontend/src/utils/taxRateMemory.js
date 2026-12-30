// Temporary suggestions only, not an accounting source. Never persist names or tax facts
// into browser storage. Actual caller scope includes instance, ledger UID, authorization and login.
const memory=new Map()
function isValidRate(rate){return typeof rate==='number'&&Number.isFinite(rate)&&rate>=0&&rate<=1}
export function getTaxRate(scope,partnerName){
 if(!scope||!partnerName)return null
 const value=memory.get(scope)?.get(partnerName)
 return isValidRate(value)?value:null
}
export function setTaxRate(scope,partnerName,rate){
 if(!scope||!partnerName||rate==null||rate==='')return
 const value=Number(rate)
 if(!isValidRate(value))return
 if(!memory.has(scope))memory.set(scope,new Map())
 memory.get(scope).set(partnerName,value)
}
export function clearTaxRateMemory(){memory.clear()}
