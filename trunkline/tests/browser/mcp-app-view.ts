import { App } from '@modelcontextprotocol/ext-apps'

const app = new App({ name: 'Literal callback form', version: '1' }, {})
const result = document.querySelector('output')
if (!result) throw new Error('Missing form output')
app.onhostcontextchanged = ({ theme }) => { if (theme) document.body.dataset.theme = theme }
app.onteardown = async () => {
  document.body.dataset.tornDown = 'true'
  return {}
}
await app.connect()
try {
  localStorage.setItem('mcp-app-probe', 'saved')
  document.body.dataset.storage = 'available'
} catch {
  document.body.dataset.storage = 'unavailable'
}
document.body.dataset.ready = 'true'
for (const button of document.querySelectorAll('button')) {
  button.disabled = false
  button.addEventListener('click', async () => {
    try {
      if (button.id === 'resource' || button.id === 'public-resource') {
        const uri = button.id === 'resource' ? 'data://state?key=a%2Fb#section' : document.body.dataset.resourceUri
        if (!uri) throw new Error('Missing resource URI')
        const response = await app.readServerResource({ uri, _meta: { 'octomate/installationId': 'wrong-source' } })
        const content = response.contents[0]
        result.textContent = `${content.uri} ${'text' in content ? content.text : ''}`
      } else {
        const response = await app.callServerTool({
          name: button.id === 'hashed' ? '__cf7556bc5a9d_submit' : button.id,
          arguments: { value: 'confirmed' }, _meta: { 'test/source': 'form', 'octomate/installationId': 'wrong-source' },
        })
        const content = response.content[0]
        result.textContent = content.type === 'text' ? content.text : 'unexpected response'
      }
    } catch (error) {
      result.textContent = error instanceof Error ? error.message : 'callback failed'
    }
  })
}
