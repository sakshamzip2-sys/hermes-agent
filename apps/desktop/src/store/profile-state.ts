import { atom } from 'nanostores'

// Kept separate from the profile orchestration module so lightweight consumers
// can observe profile changes without starting its API-routing side effects.
export const $activeGatewayProfile = atom<string>('default')
