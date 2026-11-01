<<<<<<<< HEAD:frontend/dist/assets/useBankAccounts-8YVEIus_.js
import{E as o,r as e}from"./index-ByU115U8.js";import{b as u}from"./bankAccounts-tsa-1KIW.js";function f(t={}){const{silent:s=!1}=t,a=e([]);async function c(){try{const n=await u.getBankAccounts();a.value=(n==null?void 0:n.items)||n||[]}catch{a.value=[],s||o.warning("银行账户列表加载失败，部分选项不可用")}}return{bankAccounts:a,loadBankAccounts:c}}export{f as u};
========
import{E as o,r as e}from"./index-CZVayQN9.js";import{b as u}from"./bankAccounts-BW-yC_5J.js";function f(t={}){const{silent:s=!1}=t,a=e([]);async function c(){try{const n=await u.getBankAccounts();a.value=(n==null?void 0:n.items)||n||[]}catch{a.value=[],s||o.warning("银行账户列表加载失败，部分选项不可用")}}return{bankAccounts:a,loadBankAccounts:c}}export{f as u};
>>>>>>>> master:frontend/dist/assets/useBankAccounts-ChegqLkE.js
