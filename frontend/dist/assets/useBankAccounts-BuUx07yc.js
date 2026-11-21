<<<<<<<< HEAD:frontend/dist/assets/useBankAccounts-D7zuK7B_.js
import{M as o,r as e}from"./index-Czg6Paqx.js";import{b as u}from"./bankAccounts-YRyR5t_w.js";function f(t={}){const{silent:s=!1}=t,a=e([]);async function c(){try{const n=await u.getBankAccounts();a.value=(n==null?void 0:n.items)||n||[]}catch{a.value=[],s||o.warning("银行账户列表加载失败，部分选项不可用")}}return{bankAccounts:a,loadBankAccounts:c}}export{f as u};
========
import{M as o,r as e}from"./index-Cpc2xihk.js";import{b as u}from"./bankAccounts-C_QviZ9X.js";function f(t={}){const{silent:s=!1}=t,a=e([]);async function c(){try{const n=await u.getBankAccounts();a.value=(n==null?void 0:n.items)||n||[]}catch{a.value=[],s||o.warning("银行账户列表加载失败，部分选项不可用")}}return{bankAccounts:a,loadBankAccounts:c}}export{f as u};
>>>>>>>> fix/bank-balance-history:frontend/dist/assets/useBankAccounts-BuUx07yc.js
