import { describe, expect, it } from 'vitest'

import { readmeImageSrc } from './plugin-readme-images'

const REPO = 'https://github.com/acme/securo-bank'
const COMMIT = 'a'.repeat(40)
const OTHER = 'b'.repeat(40)
const RAW = `https://raw.githubusercontent.com/acme/securo-bank/${COMMIT}`

const src = (s: unknown) => readmeImageSrc(s, REPO, COMMIT)

describe('readmeImageSrc', () => {
  it.each([
    ['docs/shot.png', `${RAW}/docs/shot.png`],
    ['./docs/shot.png', `${RAW}/docs/shot.png`],
    ['/docs/shot.png', `${RAW}/docs/shot.png`],
    ['docs/../shot.png', `${RAW}/shot.png`],
    ['docs/my%20shot.png', `${RAW}/docs/my%20shot.png`],
    [`${RAW}/docs/shot.png`, `${RAW}/docs/shot.png`],
    [`https://github.com/acme/securo-bank/blob/${COMMIT}/docs/shot.png`, `${RAW}/docs/shot.png`],
    [`https://github.com/acme/securo-bank/blob/${COMMIT}/docs/shot.png?raw=true`, `${RAW}/docs/shot.png`],
    [`https://github.com/acme/securo-bank/raw/${COMMIT}/docs/shot.png`, `${RAW}/docs/shot.png`],
    [`https://github.com/ACME/Securo-Bank/blob/${COMMIT}/shot.png`, `${RAW}/shot.png`],
  ])('loads %s from the pinned commit', (input, expected) => {
    expect(src(input)).toBe(expected)
  })

  it.each([
    // other hosts, including ones the author runs
    'https://example.com/shot.png',
    'https://acme.github.io/securo-bank/shot.png',
    'https://github.com/user-attachments/assets/33bea010-af91-483e-8231-0d695b4724be',
    '//example.com/shot.png',
    'http://raw.githubusercontent.com/acme/securo-bank/' + COMMIT + '/shot.png',
    `https://raw.githubusercontent.com:8443/acme/securo-bank/${COMMIT}/shot.png`,
    `https://user@raw.githubusercontent.com/acme/securo-bank/${COMMIT}/shot.png`,
    // a branch or another commit, which can change without a release
    `https://raw.githubusercontent.com/acme/securo-bank/main/shot.png`,
    `https://github.com/acme/securo-bank/blob/main/shot.png`,
    `https://github.com/acme/securo-bank/blob/${OTHER}/shot.png`,
    `https://raw.githubusercontent.com/acme/securo-bank/${OTHER}/shot.png`,
    // another repository
    `https://raw.githubusercontent.com/evil/securo-bank/${COMMIT}/shot.png`,
    `https://github.com/acme/other/blob/${COMMIT}/shot.png`,
    // stepping out of the commit
    '../shot.png',
    '../../evil/repo/blob/' + COMMIT + '/shot.png',
    'docs/..%2F..%2Fshot.png',
    'docs/%2e%2e/%2e%2e/shot.png',
    // not a file
    '#section',
    '',
    '   ',
    `${RAW}/`,
    `https://github.com/acme/securo-bank/tree/${COMMIT}/docs`,
    'data:image/png;base64,AAAA',
    'javascript:alert(1)',
    undefined,
    42,
  ])('keeps %s a link', (input) => {
    expect(src(input)).toBeNull()
  })

  it('loads nothing without a GitHub repository and a full commit', () => {
    expect(readmeImageSrc('shot.png', 'https://gitlab.com/acme/bank', COMMIT)).toBeNull()
    expect(readmeImageSrc('shot.png', REPO, 'main')).toBeNull()
    expect(readmeImageSrc('shot.png', REPO, 'abc123')).toBeNull()
  })
})
