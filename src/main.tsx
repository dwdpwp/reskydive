import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import Bar from './Bar';
import Overlay from './Overlay';
import Onboarding from './Onboarding';

const hash = window.location.hash;
const isOverlay = hash === '#/overlay';
const isOnboarding = hash === '#/onboarding';

if (isOverlay) {
  document.documentElement.classList.add('rd-overlay-mode');
  document.title = 'Reskydive Overlay';
} else if (isOnboarding) {
  document.documentElement.classList.add('rd-onboarding-mode');
  document.title = 'Reskydive';
} else {
  document.title = 'Reskydive';
}

const container = document.getElementById('root');
if (container) {
  createRoot(container).render(
    <StrictMode>{isOverlay ? <Overlay /> : isOnboarding ? <Onboarding /> : <Bar />}</StrictMode>,
  );
}
