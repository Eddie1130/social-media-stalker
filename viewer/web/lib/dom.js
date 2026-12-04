export function node(tag, className = '', text = '') {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== '') element.textContent = text;
  return element;
}

export function action(label, click, className = '') {
  const button = node('button', className, label);
  button.type = 'button';
  button.addEventListener('click', click);
  return button;
}

export function link(label, href, className = '') {
  const anchor = node('a', className, label);
  anchor.href = href;
  return anchor;
}
