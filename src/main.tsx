import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import Bar from './Bar';
import Overlay from './Overlay';

const isOverlay = window.location.hash === '#/overlay';

if (isOverlay) {
  document.documentElement.classList.add('rd-overlay-mode');
  document.title = 'Reskydive Overlay';
} else {
  document.title = 'Reskydive';
}

const container = document.getElementById('root');
if (container) {
  createRoot(container).render(
    <StrictMode>{isOverlay ? <Overlay /> : <Bar />}</StrictMode>,
  );
}
