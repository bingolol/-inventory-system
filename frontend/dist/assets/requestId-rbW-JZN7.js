<<<<<<<< HEAD:frontend/dist/assets/requestId-CRtKPxyh.js
import{e}from"./index-DxDI53b1.js";const n=t=>e.get("/payments",{params:t}),a=t=>e.post("/payments",t),s=t=>e.post(`/payments/${t}/reverse`),r={getPayments:n,createPayment:a,reversePayment:s};function p(){var t;return(t=globalThis.crypto)!=null&&t.randomUUID?globalThis.crypto.randomUUID():`pay-${Date.now()}-${Math.random().toString(36).slice(2,10)}`}export{p as n,r as p};
========
import{e}from"./index-BsFnY3a9.js";const n=t=>e.get("/payments",{params:t}),a=t=>e.post("/payments",t),s=t=>e.post(`/payments/${t}/reverse`),r={getPayments:n,createPayment:a,reversePayment:s};function p(){var t;return(t=globalThis.crypto)!=null&&t.randomUUID?globalThis.crypto.randomUUID():`pay-${Date.now()}-${Math.random().toString(36).slice(2,10)}`}export{p as n,r as p};
>>>>>>>> fix/334-identity-tri-state:frontend/dist/assets/requestId-rbW-JZN7.js
