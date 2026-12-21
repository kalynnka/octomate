import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import '@/styles/lonetrail.css'
import '@/styles/decorators.css'
import '@/styles/motion.css'
import '@/styles/console.css'
import App from './App'

window.addEventListener('load', () => {
  const stylesheet = document.createElement('link')
  stylesheet.rel = 'stylesheet'
  stylesheet.href = 'https://fonts.googleapis.com/css2?family=Noto+Serif+SC:wght@400;500;700;900&display=swap'
  document.head.prepend(stylesheet)
}, { once: true })

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
