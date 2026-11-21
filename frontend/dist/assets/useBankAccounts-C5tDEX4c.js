<<<<<<<< HEAD:frontend/dist/assets/useBankAccounts-BESNx8TL.js
import{M as o,r as e}from"./index-DxDI53b1.js";import{b as u}from"./bankAccounts-DZBkZ7pJ.js";function f(t={}){const{silent:s=!1}=t,a=e([]);async function c(){try{const n=await u.getBankAccounts();a.value=(n==null?void 0:n.items)||n||[]}catch{a.value=[],s||o.warning("银行账户列表加载失败，部分选项不可用")}}return{bankAccounts:a,loadBankAccounts:c}}export{f as u};
========
import{M as o,r as e}from"./index-BsFnY3a9.js";import{b as u}from"./bankAccounts-Chz24ynI.js";function f(t={}){const{silent:s=!1}=t,a=e([]);async function c(){try{const n=await u.getBankAccounts();a.value=(n==null?void 0:n.items)||n||[]}catch{a.value=[],s||o.warning("银行账户列表加载失败，部分选项不可用")}}return{bankAccounts:a,loadBankAccounts:c}}export{f as u};
>>>>>>>> fix/334-identity-tri-state:frontend/dist/assets/useBankAccounts-C5tDEX4c.js
