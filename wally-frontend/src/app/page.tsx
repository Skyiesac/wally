import Home from './Home'

export default function Page({ searchParams }: { searchParams: { app?: string | string[]; new?: string | string[] } }) {
  const appId = typeof searchParams.app === 'string' ? searchParams.app : undefined
  return <Home initialAppId={appId} startNew={!appId && searchParams.new === '1'} />
}
