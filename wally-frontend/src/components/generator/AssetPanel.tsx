'use client'

import { useEffect, useRef, useState } from 'react'
import { APIError, apiClient } from '@/lib/api/client'
import { ASSET_DRAG_TYPE, ASSET_KINDS, type ProjectAsset, type WorkspaceTurn } from '@/lib/api/types'

const accepted = '.png,.jpg,.jpeg,.webp,.svg,.ttf,.otf'
const control = 'rounded-md border border-[#dec2a9] bg-[#fffaf4] px-2 py-1 text-xs text-clay-900 hover:bg-white disabled:opacity-45'

function AssetThumbnail({ appId, asset, large }: { appId: string; asset: ProjectAsset; large?: boolean }) {
  const target = useRef<HTMLDivElement>(null)
  const [visible, setVisible] = useState(false)
  const [url, setUrl] = useState<string>()
  const [error, setError] = useState(false)
  const family = 'AssetPreview' + asset.id.replace(/-/g, '')
  useEffect(() => {
    if (!target.current) return
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) {
        setVisible(true)
        observer.disconnect()
      }
    })
    observer.observe(target.current)
    return () => observer.disconnect()
  }, [])
  useEffect(() => {
    if (!visible) return
    const controller = new AbortController()
    let currentUrl: string | undefined
    let font: FontFace | undefined
    setError(false)
    setUrl(undefined)
    void apiClient.assetContent(appId, asset, controller.signal).then(async (blob) => {
      if (controller.signal.aborted) return
      currentUrl = URL.createObjectURL(blob)
      if (asset.family && large) {
        font = await new FontFace(family, `url("${currentUrl}")`).load()
        if (!controller.signal.aborted) document.fonts.add(font)
      }
      if (!controller.signal.aborted) setUrl(currentUrl)
    }).catch(() => { if (!controller.signal.aborted) setError(true) })
    return () => {
      controller.abort()
      if (font) document.fonts.delete(font)
      if (currentUrl) URL.revokeObjectURL(currentUrl)
    }
  }, [appId, asset.id, asset.blob_id, asset.family, family, large, visible])
  return (
    <div ref={target} className={`grid place-items-center overflow-hidden rounded-md bg-[#f4e3d1] text-clay-800 ${large ? 'min-h-20 px-2 py-2' : 'h-10 w-10 shrink-0'}`}>
      {asset.family && (!large || url) ? (
        <span className={large ? 'text-lg' : 'text-sm'} style={{ fontFamily: large ? family : undefined }}>
          {large ? 'The quick brown fox 0123456789' : 'Aa'}
        </span>
      ) : url ? (
        // Local blob URL from a project-authorized response.
        // eslint-disable-next-line @next/next/no-img-element
        <img src={url} alt={large ? asset.name : ''} draggable={false} className={large ? 'max-h-28 max-w-full object-contain' : 'h-10 w-10 object-contain'} />
      ) : <span className="text-[10px]">{error ? 'Unavailable' : asset.extension.toUpperCase()}</span>}
    </div>
  )
}

export function AssetPanel({ appId, revisionId, assets, busy, loading, error, onRefresh, onAttach, onEdit, onUnlock }: {
  appId: string
  revisionId: string
  assets: ProjectAsset[]
  busy: boolean
  loading: boolean
  error?: Error | null
  onRefresh: () => Promise<unknown>
  onAttach: (asset: ProjectAsset) => void
  onEdit: (edit: WorkspaceTurn) => void
  onUnlock: () => void
}) {
  const [search, setSearch] = useState('')
  const [type, setType] = useState('')
  const [selected, setSelected] = useState<string>()
  const [name, setName] = useState('')
  const [editRevision, setEditRevision] = useState('')
  const [kind, setKind] = useState<ProjectAsset['kind']>('Image')
  const [confirm, setConfirm] = useState(false)
  const [working, setWorking] = useState(false)
  const [drop, setDrop] = useState(false)
  const [message, setMessage] = useState('')
  const uploadInput = useRef<HTMLInputElement>(null)
  const replaceInput = useRef<HTMLInputElement>(null)
  const inFlight = useRef(false)
  const details = assets.find((asset) => asset.id === selected)
  const shown = assets.filter((asset) => (!type || asset.kind === type) && asset.name.toLowerCase().includes(search.trim().toLowerCase()))
  const disabled = busy || working
  const canUpload = !disabled && !error

  async function perform(task: () => Promise<void>) {
    if (inFlight.current) return
    inFlight.current = true
    setWorking(true)
    setMessage('')
    try {
      await task()
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Wally couldn’t update the asset.')
    } finally {
      await onRefresh()
      setWorking(false)
      inFlight.current = false
    }
  }

  function upload(files: File[]) {
    if (!canUpload || !files.length) return
    void perform(async () => {
      const failures = []
      for (const file of files) {
        try {
          await apiClient.uploadAsset(appId, file)
        } catch (reason) {
          failures.push(`${file.name} · ${reason instanceof Error ? reason.message : 'Upload failed.'}`)
        }
      }
      if (failures.length) setMessage(failures.join('\n'))
    })
  }

  function download(asset: ProjectAsset) {
    void perform(async () => {
      const url = URL.createObjectURL(await apiClient.assetContent(appId, asset))
      const link = document.createElement('a')
      link.href = url
      link.download = asset.name
      link.click()
      window.setTimeout(() => URL.revokeObjectURL(url), 1000)
    })
  }

  return (
    <section aria-label="Project assets"
      className={`shrink-0 border-b border-[#edd9c7] px-3 py-2 text-clay-900 ${drop ? 'bg-[#f1dbc6]' : 'bg-[#fff7ee]'}`}
      onDragOver={(event) => {
        if (canUpload && event.dataTransfer.types.includes('Files')) { event.preventDefault(); setDrop(true) }
      }}
      onDragLeave={(event) => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDrop(false) }}
      onDrop={(event) => {
        if (!event.dataTransfer.files.length) return
        event.preventDefault()
        setDrop(false)
        upload(Array.from(event.dataTransfer.files))
      }}>
      <div className="flex flex-wrap items-center gap-2">
        <input ref={uploadInput} type="file" multiple hidden accept={accepted}
          onChange={(event) => { upload(Array.from(event.target.files ?? [])); event.target.value = '' }} />
        <input ref={replaceInput} type="file" hidden accept={details ? ['jpg', 'jpeg'].includes(details.extension) ? '.jpg,.jpeg' : '.' + details.extension : accepted}
          onChange={(event) => {
            const file = event.target.files?.[0]
            event.target.value = ''
            if (!file || !details || disabled) return
            void perform(async () => {
              const result = await apiClient.replaceAsset(appId, revisionId, details, file)
              if (result.edit) onEdit(result.edit)
            })
          }} />
        <input className={`${control} min-w-24 flex-1`} type="search" placeholder="Search assets" aria-label="Search assets"
          value={search} onChange={(event) => setSearch(event.target.value)} />
        <select aria-label="Filter by asset type" className={control} value={type} onChange={(event) => setType(event.target.value)}>
          <option value="">All types</option>
          {ASSET_KINDS.map((entry) => <option key={entry}>{entry}</option>)}
        </select>
        <button type="button" className={control} disabled={!canUpload} onClick={() => uploadInput.current?.click()}>
          {working ? 'Working…' : 'Upload files'}
        </button>
      </div>
      {error ? (
        <p className="mt-2 text-xs" role="alert">
          {error.message}{' '}
          {error instanceof APIError && error.status === 403 && <button type="button" className="underline" onClick={onUnlock}>Enter project key</button>}
        </p>
      ) : loading ? <p className="mt-2 text-xs" role="status">Loading assets…</p> : shown.length ? (
        <ul className="mt-2 flex max-h-24 flex-wrap gap-1.5 overflow-y-auto">
          {shown.map((asset) => (
            <li key={asset.id}>
              <button type="button" draggable={!busy} title={asset.name} aria-pressed={selected === asset.id}
                onDragStart={(event) => {
                  event.dataTransfer.setData(ASSET_DRAG_TYPE, JSON.stringify({ id: asset.id, font: !!asset.family }))
                  event.dataTransfer.effectAllowed = 'copy'
                }}
                onClick={() => {
                  setSelected(selected === asset.id ? undefined : asset.id)
                  setName(asset.name)
                  setEditRevision(asset.revision)
                  setKind(asset.kind)
                  setConfirm(false)
                }}
                className={`flex w-36 items-center gap-2 rounded-lg border px-1.5 py-1 text-left text-xs hover:bg-white ${selected === asset.id ? 'border-[#a86e45]' : 'border-[#ead3bd]'}`}>
                <AssetThumbnail appId={appId} asset={asset} />
                <span className="min-w-0">
                  <span className="block truncate font-medium">{asset.name}</span>
                  <span className="text-clay-700">{asset.archived ? 'Archived · In use' : asset.referenced ? 'In use' : asset.kind}</span>
                </span>
              </button>
            </li>
          ))}
        </ul>
      ) : <p className="mt-2 text-xs">{assets.length ? 'No assets match.' : 'Drop files here or use Upload files.'}</p>}
      {details && (
        <div className="mt-2 flex max-h-40 flex-wrap items-center gap-2 overflow-y-auto rounded-md border border-[#ead3bd] p-2">
          <AssetThumbnail appId={appId} asset={details} large />
          {!details.archived && (
            <form className="flex flex-1 flex-wrap gap-1" onSubmit={(event) => {
              event.preventDefault()
              void perform(async () => {
                const updated = await apiClient.updateAsset(appId, { ...details, revision: editRevision }, name, kind)
                setEditRevision(updated.revision)
              })
            }}>
              <input aria-label="Asset filename" className={`${control} min-w-24 flex-1`} value={name} maxLength={120}
                onChange={(event) => setName(event.target.value)} />
              {!details.family && (
                <select aria-label="Asset type" className={control} value={kind}
                  onChange={(event) => setKind(event.target.value as ProjectAsset['kind'])}>
                  {ASSET_KINDS.filter((entry) => entry !== 'Font').map((entry) => <option key={entry}>{entry}</option>)}
                </select>
              )}
              <button className={control} disabled={disabled || (name === details.name && kind === details.kind)}>Save</button>
            </form>
          )}
          <div className="flex flex-wrap gap-1">
            <button type="button" className={control} onClick={() => onAttach(details)}>Attach to chat</button>
            <button type="button" className={control} disabled={working} onClick={() => download(details)}>Download</button>
            <button type="button" className={control} disabled={disabled} onClick={() => replaceInput.current?.click()}>Replace</button>
            {!details.archived && !confirm && <button type="button" className={control} disabled={disabled}
              onClick={() => setConfirm(true)}>Delete</button>}
          </div>
          {confirm && (
            <div className="flex w-full flex-wrap items-center gap-2 text-xs" role="alert">
              <span>{details.referenced ? 'This app uses the asset. Its current and saved versions will keep their copies.' : 'Remove this asset from the library?'}</span>
              <button type="button" className={control} disabled={disabled} onClick={() => void perform(async () => {
                await apiClient.deleteAsset(appId, details, confirm)
                setSelected(undefined)
                setConfirm(false)
              })}>Remove asset</button>
              <button type="button" className={control} onClick={() => setConfirm(false)}>Cancel</button>
            </div>
          )}
        </div>
      )}
      {message && <p role="alert" className="mt-2 max-h-20 overflow-auto whitespace-pre-line text-xs text-red-800">{message}</p>}
    </section>
  )
}
