const { ipcRenderer } = require('electron')

ipcRenderer.once('installing', () => {
  document.getElementById('stage').textContent = 'Installing dependencies'
  document.querySelector('section p').textContent = 'Downloading the components your integrations need.'
})

ipcRenderer.once('prompt-username', () => {
  const form = document.querySelector('form')
  const input = form.elements.username
  const button = form.querySelector('button')
  const hint = document.getElementById('hint')
  const validate = () => {
    const tooLong = [...input.value].length > 100
    input.setAttribute('aria-invalid', String(tooLong))
    hint.textContent = tooLong ? 'Use 100 characters or fewer.' : ''
    button.disabled = tooLong || !input.value.trim()
  }

  document.querySelector('section').hidden = true
  form.hidden = false
  validate()
  input.focus()
  input.addEventListener('input', validate)
  form.addEventListener('submit', event => {
    event.preventDefault()
    if (button.disabled) return
    input.disabled = button.disabled = true
    button.textContent = 'Opening…'
    ipcRenderer.send('choose-username', input.value.trim())
  })
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape' && !input.disabled) window.close()
  })
})
