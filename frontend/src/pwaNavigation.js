export function matchesAppNavigation({ request, sameOrigin, url }) {
  return Boolean(
    sameOrigin &&
    request?.mode === 'navigate' &&
    (url?.pathname === '/' || url?.pathname === '/index.html')
  );
}

export function handleNavigationFetchSuccess({ response }) {
  if (response && response.status >= 500) {
    throw new Error('Companion frontend unavailable');
  }
  return response;
}
