export function loadingView(label = '載入中') {
  const element = document.createElement('div');
  element.className = 'viewer-skeleton';
  element.setAttribute('role', 'status');
  element.setAttribute('aria-label', label);
  for (let i = 0; i < 3; i += 1) element.append(document.createElement('span'));
  return element;
}

export function emptyView(title = '目前沒有資料', detail = '') {
  const section = document.createElement('section');
  section.className = 'viewer-state';
  const heading = document.createElement('h2');
  heading.textContent = title;
  section.append(heading);
  if (detail) {
    const copy = document.createElement('p');
    copy.textContent = detail;
    section.append(copy);
  }
  return section;
}

export function errorView(message, retry) {
  const element = emptyView('無法載入資料', message);
  element.setAttribute('role', 'alert');
  if (retry) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = '再試一次';
    button.addEventListener('click', retry);
    element.append(button);
  }
  return element;
}
