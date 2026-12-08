'use client'

import { useEffect, useState } from 'react'
import HeroArt from '@/components/ui/HeroArt'
import GeneratorModal from '@/components/generator/GeneratorModal'
import { StyleGallery } from '@/components/generator/StyleGallery'
import type { StyleSelection } from '@/lib/api/types'
import { useApps } from '@/lib/api/hooks'

export default function Home() {
  const [generatorOpen, setGeneratorOpen] = useState(false)
  const [appId, setAppId] = useState<string>()
  const [idea, setIdea] = useState('')
  const [style, setStyle] = useState<StyleSelection>('auto')
  const apps = useApps(process.env.NEXT_PUBLIC_DEMO_USER_ID || 'user-demo-001')

  useEffect(() => {
    const id = new URLSearchParams(window.location.search).get('app')
    if (id) {
      setAppId(id)
      setGeneratorOpen(true)
    }
  }, [])

  function selectApp(id?: string) {
    setAppId(id)
    const url = new URL(window.location.href)
    if (id) url.searchParams.set('app', id)
    else url.searchParams.delete('app')
    window.history.replaceState(null, '', url)
  }
  const steps = [
    {
      n: '01',
      title: 'Describe',
      body: 'Tell Wally what you want to build in plain language — no code required.',
    },
    {
      n: '02',
      title: 'Generate',
      body: 'We produce Flutter code, auto-validated for safety and structure, refined until it passes.',
    },
    {
      n: '03',
      title: 'Build & download',
      body: 'A signed APK is compiled in Docker and ready to install on any Android device.',
    },
  ]

  return (
    <main className="min-h-screen">
      <nav className="max-w-6xl mx-auto flex items-center justify-between px-6 py-6">
        <span className="font-display text-2xl font-bold text-clay-900">Wally</span>
        <div className="hidden md:flex items-center gap-8 text-sm text-ink-600">
          <a href="#how" className="hover:text-clay-700 transition-colors">How it works</a>
          <a href="#features" className="hover:text-clay-700 transition-colors">Features</a>
        </div>
        <div className="flex items-center gap-3">
          {!!apps.data?.length && (
            <details className="relative text-sm">
              <summary className="cursor-pointer rounded-lg px-2 py-2 font-medium text-clay-900">My apps</summary>
              <ul className="absolute right-0 z-20 max-h-72 w-56 overflow-auto rounded-xl border border-earth-200 bg-white p-2 shadow-paper">
                {apps.data.map((app) => (
                  <li key={app.id}>
                    <button type="button" onClick={() => { selectApp(app.id); setGeneratorOpen(true) }}
                      className="w-full truncate rounded-lg px-2 py-2 text-left text-clay-900 hover:bg-earth-100">
                      {app.name}
                    </button>
                  </li>
                ))}
              </ul>
            </details>
          )}
          <button onClick={() => setGeneratorOpen(true)} className="watercolor-btn !py-2 !px-5 text-sm">
            Get Started
          </button>
        </div>
      </nav>

      <section className="max-w-6xl mx-auto px-6 pt-10 pb-24 grid lg:grid-cols-2 gap-14 lg:gap-16 items-center">
        <div className="space-y-7">
          <span className="inline-flex items-center gap-2 rounded-full bg-sand-100 border border-sand-300/60 px-4 py-1.5 text-xs font-medium text-sand-700 tracking-wide">
            AI App Generator
          </span>
          <h1 className="text-5xl sm:text-6xl font-display font-bold text-clay-900 leading-[1.05] text-balance">
            Describe your app in plain words. <span className="italic text-clay-500">We&apos;ll paint the rest.</span>
          </h1>
          <p className="text-lg text-ink-600 font-serif leading-relaxed max-w-md">
            Wally turns your idea into production-ready Flutter code, builds the APK, and hands you a
            downloadable Android app — no coding required.
          </p>
          <form onSubmit={(event) => { event.preventDefault(); setGeneratorOpen(true) }} className="space-y-3">
            <label className="sr-only" htmlFor="homepage-prompt">Describe your app</label>
            <textarea id="homepage-prompt" value={idea} onChange={(event) => setIdea(event.target.value)}
              maxLength={2000} rows={3} placeholder="Describe the app you want to build…"
              className="block w-full resize-y rounded-2xl border border-[#dfc5ad] bg-[#fffaf4] px-4 py-3 text-sm text-clay-900 placeholder:text-clay-700/70 focus:outline-none focus:ring-2 focus:ring-clay-400" />
            <StyleGallery value={style} onChange={setStyle} />
            <div className="flex flex-wrap items-center gap-4">
              <button type="submit" className="watercolor-btn">Start building</button>
              <a href="#how" className="text-sm font-medium text-clay-800 underline decoration-[#c09675] underline-offset-4">
                See how it works
              </a>
            </div>
          </form>
          <ul className="flex flex-wrap gap-x-6 gap-y-2 text-sm text-ink-500">
            <li>✓ No code needed</li>
            <li>✓ Free build credits</li>
            <li>✓ Flutter-powered</li>
          </ul>
        </div>

        <HeroArt />
      </section>

      <section id="how" className="max-w-6xl mx-auto px-6 pb-24">
        <h2 className="text-center font-display text-3xl text-clay-900 mb-12">
          From idea to APK in three steps
        </h2>
        <div className="grid md:grid-cols-3 gap-6">
          {steps.map((s) => (
            <div key={s.n} className="paper-card brush-stroke p-7">
              <div className="font-display text-4xl text-sand-400 mb-3">{s.n}</div>
              <h3 className="font-display text-xl text-clay-900 mb-2">{s.title}</h3>
              <p className="text-sm text-ink-500 leading-relaxed">{s.body}</p>
            </div>
          ))}
        </div>
      </section>

      <footer className="py-10 text-center text-xs text-ink-400">
        Wally · made with watercolor &amp; code
      </footer>

      <GeneratorModal open={generatorOpen} initialAppId={appId} initialPrompt={idea} initialStyle={style} onAppOpen={selectApp}
        onClose={() => { setGeneratorOpen(false); selectApp() }} />
    </main>
  )
}
