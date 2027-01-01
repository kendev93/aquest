import { readFileSync, readdirSync } from 'node:fs'
import { resolve } from 'node:path'

import { describe, expect, it } from 'vitest'

import guides from './pageGuides.json'

// vitest 运行时 import.meta.url 不是 file: 协议，用进程工作目录定位源码
//（这些用例都在 web-ui 目录下执行）。
const pagesDir = resolve(process.cwd(), 'src', 'pages')
const routerSource = readFileSync(resolve(process.cwd(), 'src', 'router.ts'), 'utf-8')
// 路由表把首页路径抽成了 HOME_PATH 常量，源码文本断言前先还原成字面量路径。
const homePath = /export const HOME_PATH = '([^']+)'/.exec(routerSource)?.[1]
const routerLiteralSource = homePath ? routerSource.replaceAll('HOME_PATH', `'${homePath}'`) : routerSource

function pageFiles(): string[] {
  return readdirSync(pagesDir).filter((name) => name.endsWith('.vue'))
}

// 标题区抽成 PageIntro 之后，页面把说明的 key 交给它的 guide-key；
// 没有标题区的页面（策略池详情）仍然直挂 <PageGuide page-key="…">。
// 两种写法都算「这个页面挂了说明」。
const GUIDE_TAG = /<(PageIntro|PageGuide)\b([^<]*)>/g
const GUIDE_KEY = /(?:page-key|guide-key)="([^"]+)"/

function guideKeysOf(source: string): string[] {
  const keys: string[] = []
  for (const tag of source.match(GUIDE_TAG) ?? []) {
    const key = GUIDE_KEY.exec(tag)
    if (key) keys.push(key[1])
  }
  return keys
}

function pageSource(file: string): string {
  return readFileSync(pagesDir + '/' + file, 'utf-8')
}

function pageKeysMentioned(): Map<string, string> {
  const found = new Map<string, string>()
  for (const file of pageFiles()) {
    for (const key of guideKeysOf(pageSource(file))) found.set(key, file)
  }
  return found
}

describe('pageGuides', () => {
  it('每个页面都挂了一份说明', () => {
    const missing = pageFiles().filter((file) => guideKeysOf(pageSource(file)).length === 0)
    expect(missing).toEqual([])
  })

  it('每条说明都被某个页面用上了，没有孤儿条目', () => {
    const mentioned = pageKeysMentioned()
    const orphans = guides.guides.filter((guide) => !mentioned.has(guide.key)).map((g) => g.key)
    expect(orphans).toEqual([])
  })

  it('每个页面引用的 key 在数据源里都存在', () => {
    const known = new Set(guides.guides.map((guide) => guide.key))
    for (const key of pageKeysMentioned().keys()) {
      expect(known.has(key), `页面引用了不存在的说明 ${key}`).toBe(true)
    }
  })

  it('路由表里收录了每个功能页的路径', () => {
    for (const guide of guides.guides) {
      expect(routerLiteralSource, `router.ts 缺少 ${guide.path} 的路由`).toContain(
        `prefix('${guide.path}')`,
      )
    }
  })

  it('必填字段都写满了', () => {
    for (const guide of guides.guides) {
      expect(guide.summary.length, `${guide.key} 缺摘要`).toBeGreaterThan(10)
      expect(guide.useCases.length, `${guide.key} 缺适用场景`).toBeGreaterThan(0)
      expect(guide.steps.length, `${guide.key} 缺操作步骤`).toBeGreaterThan(0)
      expect(guide.answers.length, `${guide.key} 缺「能回答什么」`).toBeGreaterThan(0)
      expect(guide.limits.length, `${guide.key} 缺「不能回答什么」`).toBeGreaterThan(0)
      expect(guide.caliber.length, `${guide.key} 缺口径提醒`).toBeGreaterThan(0)
    }
  })

  it('「下一步」指向的都是真实存在的页面', () => {
    const known = new Set(guides.guides.map((guide) => guide.path))
    for (const guide of guides.guides) {
      for (const next of guide.next) {
        expect(known.has(next.path), `${guide.key} 的下一步指向了不存在的 ${next.path}`).toBe(true)
      }
    }
  })

  it('上下文工具移出一级导航，页面统一交给 AppTopbar 渲染', () => {
    const contextualTools = new Set(['/swing-research', '/instrument-lab', '/history-compare'])
    for (const guide of guides.guides) {
      const navEntry = `{ path: '${guide.path}', label:`
      expect(routerLiteralSource.includes(navEntry), guide.path).toBe(!contextualTools.has(guide.path))
    }
    // 以前每个页面都手抄一遍 16 项导航，加页面要全改；现在只认这一个组件。
    for (const file of pageFiles()) {
      const source = readFileSync(pagesDir + '/' + file, 'utf-8')
      expect(source, `${file} 应改用 AppTopbar 而不是手写导航`).toContain('<AppTopbar />')
    }
  })

  it('key 不重复', () => {
    const keys = guides.guides.map((guide) => guide.key)
    expect(new Set(keys).size).toBe(keys.length)
  })
})
