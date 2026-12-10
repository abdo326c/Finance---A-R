import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './utils/workspace'
import './index.css'
import App from './App.tsx'
import ErrorBoundary from './components/ErrorBoundary'
import { installChunkReloadHandler } from './utils/chunkReload'

installChunkReloadHandler()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary fullPage>
      <App />
    </ErrorBoundary>
  </StrictMode>,
)
