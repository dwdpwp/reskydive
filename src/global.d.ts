import type { ReskydiveApi } from './types';

declare global {
  interface Window {
    reskydive: ReskydiveApi;
  }
}

export {};
