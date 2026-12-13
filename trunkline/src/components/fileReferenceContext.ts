import { createContext } from 'react'

export const FileReferenceLocation = createContext<{ threadId: string; directory: string } | null>(null)
