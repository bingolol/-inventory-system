// 登录页边界（P1-2）：登录页不加载任何需要鉴权的数据，拦截器也不在同址反复跳转。

export const isLoginPath = (path) => path === '/login'

export const shouldLoadLayoutData = (path, isLoggedIn) => !isLoginPath(path) && !!isLoggedIn

/**
 * 401 兜底跳转。已经在 /login 时返回 false 且不导航，避免同址刷新死循环。
 * navigate 可注入，便于单测断言「没有发生跳转」。
 */
export function redirectToLogin(pathname, navigate = (url) => { window.location.href = url }) {
  if (isLoginPath(pathname)) return false
  navigate('/login')
  return true
}
