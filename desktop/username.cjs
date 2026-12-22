const { contextBridge, ipcRenderer } = require('electron')

if (process.isMainFrame) {
  const username = ipcRenderer.sendSync('suggest-username')
  if (username) {
    contextBridge.exposeInMainWorld('octomateSetup', {
      username,
      choose: name => ipcRenderer.invoke('choose-username', name),
    })
  }
}
