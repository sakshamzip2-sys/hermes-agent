import wrapAnsiNpm from 'wrap-ansi'

import { lruEvict } from './lru.js'

type WrapAnsiOptions = {
  hard?: boolean
  wordWrap?: boolean
  trim?: boolean
}

const wrapAnsiBun = typeof Bun !== 'undefined' && typeof Bun.wrapAnsi === 'function' ? Bun.wrapAnsi : null
const wrapAnsiImpl: (input: string, columns: number, options?: WrapAnsiOptions) => string = wrapAnsiBun ?? wrapAnsiNpm

const WRAP_CACHE_LIMIT = 4096
const wrapCache = new Map<string, string>()
const PLAIN_ASCII_TEXT = /^[\x20-\x7e\n]*$/

function wrapPlainAsciiLine(input: string, columns: number): string {
  const rows = ['']

  for (const [index, word] of input.split(' ').entries()) {
    let rowLength = rows[rows.length - 1]!.length

    if (index !== 0) {
      if (rowLength >= columns) {
        rows.push('')
        rowLength = 0
      }

      rows[rows.length - 1] += ' '
      rowLength += 1
    }

    if (word.length > columns) {
      const remainingColumns = columns - rowLength
      const breaksStartingThisLine = 1 + Math.floor((word.length - remainingColumns - 1) / columns)
      const breaksStartingNextLine = Math.floor((word.length - 1) / columns)

      if (breaksStartingNextLine < breaksStartingThisLine) {
        rows.push('')
      }

      let visible = rows[rows.length - 1]!.length

      for (let offset = 0; offset < word.length; offset += 1) {
        const character = word[offset]!

        if (visible + 1 <= columns) {
          rows[rows.length - 1] += character
        } else {
          rows.push(character)
          visible = 0
        }

        visible += 1

        if (visible === columns && offset < word.length - 1) {
          rows.push('')
          visible = 0
        }
      }

      continue
    }

    if (rowLength + word.length > columns && rowLength > 0 && word.length > 0) {
      rows.push('')
    }

    rows[rows.length - 1] += word
  }

  return rows.join('\n')
}

function canUsePlainAsciiPath(input: string, columns: number, options: WrapAnsiOptions): boolean {
  return (
    Number.isInteger(columns) &&
    columns > 0 &&
    options.hard === true &&
    options.trim === false &&
    options.wordWrap !== false &&
    PLAIN_ASCII_TEXT.test(input)
  )
}

function computeWrap(input: string, columns: number, options: WrapAnsiOptions): string {
  if (canUsePlainAsciiPath(input, columns, options)) {
    return input.split('\n').map(line => wrapPlainAsciiLine(line, columns)).join('\n')
  }

  return wrapAnsiImpl(input, columns, options)
}

function wrapAnsi(input: string, columns: number, options: WrapAnsiOptions = {}): string {
  if (!input) {
    return computeWrap(input, columns, options)
  }

  const key = `${columns}|${options.hard ?? ''}|${options.trim ?? ''}|${options.wordWrap ?? ''}|${input}`
  const cached = wrapCache.get(key)

  if (cached !== undefined) {
    wrapCache.delete(key)
    wrapCache.set(key, cached)

    return cached
  }

  const result = computeWrap(input, columns, options)

  if (wrapCache.size >= WRAP_CACHE_LIMIT) {
    wrapCache.delete(wrapCache.keys().next().value!)
  }

  wrapCache.set(key, result)

  return result
}

function wrapCacheSize(): number {
  return wrapCache.size
}

function evictWrapCache(keepRatio = 0): void {
  lruEvict(wrapCache, keepRatio)
}

export { evictWrapCache, wrapAnsi, wrapCacheSize }
