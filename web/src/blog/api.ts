import type { BlogConfig, LinkedInStatus, MediaItem, NewPost, Post, StockResult } from './types'

/**
 * Cliente da API do blog. Leitura é pública; escrita passa pelo painel e vai
 * sempre com o ID token do Firebase no header — o token é buscado a cada
 * chamada (`getToken`) porque ele expira em uma hora e o SDK renova sozinho.
 */
export class ApiError extends Error {
  readonly status: number
  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(url, init)
  } catch (cause) {
    throw new ApiError(`falha de rede: ${(cause as Error).message}`, 0)
  }
  const body = await res.json().catch(() => ({}))
  if (!res.ok) throw new ApiError((body as { error?: string }).error || `HTTP ${res.status}`, res.status)
  return body as T
}

/**
 * Cabeçalhos de toda chamada do painel: quem é a pessoa (login) e a prova de que a chamada sai do
 * site, num navegador de verdade (App Check, `lib/firebase.ts`). O servidor recusa com 403 o que
 * chegar sem a prova (`api/guard/`). Buscados a cada chamada: os dois vencem em uma hora.
 */
const credentials = async (getToken: TokenGetter, getProof: TokenGetter): Promise<Record<string, string>> => ({
  Authorization: `Bearer ${await getToken()}`,
  'X-Firebase-AppCheck': await getProof(),
})

const json = (method: string, headers: Record<string, string>, body?: unknown): RequestInit => ({
  method,
  headers: { ...headers, 'content-type': 'application/json' },
  ...(body === undefined ? {} : { body: JSON.stringify(body) }),
})

/**
 * O Firebase Hosting corta o rewrite para o Cloud Run em 60 s, e gerar um post leva 60-70 s:
 * o servidor terminava e o painel recebia 504. Operações longas vão direto ao Cloud Run (limite
 * de 1000 s); o backend libera CORS para o site nas rotas de `/api/blog/admin/`.
 *
 * DUAS origens, na ordem: o alias antigo `*.a.run.app` primeiro (o que os vídeos já usam) e a
 * URL canônica da região como reserva. Medido em 2026-12-12: no celular o painel caía em
 * "falha de rede: Failed to fetch" sem NENHUMA requisição chegar ao Cloud Run — quando a falha
 * é de rede (status 0), a próxima origem tenta; erro HTTP do servidor não troca de origem,
 * porque aí o servidor respondeu e repetir a operação poderia duplicar o post.
 */
export const LONG_BASES = [
  'https://portfolio-api-isf23x3ntq-rj.a.run.app',
  'https://portfolio-api-394784830589.southamerica-east1.run.app',
]
/** A primeira origem — vídeo do recorte e prévia usam esta. */
export const LONG_BASE = LONG_BASES[0]

/**
 * Falha de rede que já dura mais que isto NÃO tenta a outra origem: o bloqueio de rede morre em
 * milissegundos, enquanto uma geração que o servidor processou leva segundos — repetir essa
 * poderia gravar o post duas vezes. Vale só para `callLong`.
 */
export const RETRY_WINDOW_MS = 3000

export type TokenGetter = () => Promise<string>

export const blogApi = {
  async list(): Promise<Post[]> {
    return (await request<{ posts: Post[] }>('/api/blog/posts')).posts
  },

  /** `null` (e não erro) quando o slug não existe: a página mostra "post não encontrado". */
  async get(slug: string): Promise<Post | null> {
    try {
      return (await request<{ post: Post }>(`/api/blog/posts/${encodeURIComponent(slug)}`)).post
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) return null
      throw err
    }
  },

  admin(getToken: TokenGetter, getProof: TokenGetter) {
    const call = async <T>(url: string, method = 'GET', body?: unknown): Promise<T> =>
      request<T>(url, json(method, await credentials(getToken, getProof), body))
    const callLong = async <T>(url: string, method: string, body?: unknown): Promise<T> => {
      const init = json(method, await credentials(getToken, getProof), body)
      let falha: unknown
      for (const base of LONG_BASES) {
        const inicio = Date.now()
        try {
          return await request<T>(`${base}${url}`, init)
        } catch (err) {
          // status 0 = a requisição não chegou (rede/DNS/bloqueio) e demorou pouco: vale tentar a
          // outra origem. Erro HTTP, ou falha demorada, NÃO repete — o servidor pode ter processado.
          const rapida = Date.now() - inicio < RETRY_WINDOW_MS
          if (!(err instanceof ApiError) || err.status !== 0 || !rapida) throw err
          falha = err
        }
      }
      throw falha
    }

    return {
      list: async () => (await call<{ posts: Post[] }>('/api/blog/admin/posts')).posts,
      config: async () => (await call<{ config: BlogConfig }>('/api/blog/admin/config')).config,
      saveConfig: async (patch: Partial<BlogConfig>) =>
        (await call<{ config: BlogConfig }>('/api/blog/admin/config', 'PATCH', patch)).config,

      generate: async (topic = '', research?: boolean) =>
        (await callLong<{ post: Post }>('/api/blog/admin/generate', 'POST', { topic, context: '', research })).post,
      /** o autor escolhe o tema; o servidor pesquisa na internet e escreve sobre ELE */
      generateFromTopic: async (topic: string) =>
        (await callLong<{ post: Post }>('/api/blog/admin/generate', 'POST', { topic, mode: 'topic' })).post,
      /** reflexão curta, sem notícia; tema vazio gira entre os cadastrados no servidor */
      generateReflection: async (topic = '', withImage = true) =>
        (await callLong<{ post: Post }>('/api/blog/admin/generate', 'POST', { topic, mode: 'reflection', withImage })).post,
      create: async (draft: NewPost) =>
        (await call<{ post: Post }>('/api/blog/admin/posts', 'POST', draft)).post,
      update: async (id: string, patch: Partial<Post>) =>
        (await call<{ post: Post }>(`/api/blog/admin/posts/${id}`, 'PATCH', patch)).post,
      revise: async (id: string, instruction: string) =>
        (await callLong<{ post: Post }>(`/api/blog/admin/posts/${id}/revise`, 'POST', { instruction })).post,
      /** gera uma capa nova com IA a partir de um prompt */
      cover: async (id: string, prompt?: string) =>
        (await callLong<{ post: Post }>(`/api/blog/admin/posts/${id}/cover`, 'POST', { prompt })).post,
      /** edita a capa ATUAL a partir de um pedido em português (a imagem entra como referência) */
      editCover: async (id: string, instruction: string) =>
        (await callLong<{ post: Post }>(`/api/blog/admin/posts/${id}/cover`, 'POST', { instruction })).post,
      /** escolhe uma imagem já catalogada — `null` tira a capa */
      setCover: async (id: string, hash: string | null) =>
        (await call<{ post: Post }>(`/api/blog/admin/posts/${id}/cover`, 'POST', { hash })).post,

      linkedin: {
        status: async () => call<LinkedInStatus>('/api/blog/admin/linkedin'),
        /** devolve a URL de autorização; a janela do navegador vai para lá */
        connect: async () => (await call<{ url: string }>('/api/blog/admin/linkedin/connect', 'POST')).url,
        disconnect: async () => call<{ ok: boolean }>('/api/blog/admin/linkedin/disconnect', 'POST'),
        saveApp: async (clientId: string, clientSecret: string) =>
          call<LinkedInStatus>('/api/blog/admin/linkedin/app', 'POST', { clientId, clientSecret }),
        /** dispara um aviso de teste pela régua — confirma que o e-mail sai */
        testAlert: async () => call<{ sent: boolean; configured: boolean; reason: string }>('/api/blog/admin/linkedin/test-alert', 'POST'),
        /** manda o próximo da fila agora; `null` quando a fila está vazia */
        shareNow: async () => (await call<{ post: Post | null }>('/api/blog/admin/linkedin/share', 'POST')).post,
      },

      /** manda ESTE post ao LinkedIn agora; o servidor recusa rascunho e post já compartilhado */
      redoClip: async (id: string, instruction: string) =>
        (await call<{ post: Post }>(`/api/blog/admin/posts/${id}/clip/redo`, 'POST', { instruction })).post,
      shareToLinkedin: async (id: string) =>
        (await callLong<{ post: Post }>(`/api/blog/admin/posts/${id}/linkedin/share`, 'POST')).post,

      media: {
        list: async () => (await call<{ items: MediaItem[] }>('/api/blog/admin/media')).items,
        generate: async (prompt: string, alt = '') =>
          (await call<{ item: MediaItem }>('/api/blog/admin/media/generate', 'POST', { prompt, alt })).item,
        searchStock: async (q: string) =>
          (await call<{ results: StockResult[] }>(`/api/blog/admin/media/stock?q=${encodeURIComponent(q)}`)).results,
        importStock: async (r: StockResult, alt = '') =>
          (await call<{ item: MediaItem }>('/api/blog/admin/media/stock', 'POST',
            { url: r.url, credit: r.credit, sourceUrl: r.sourceUrl, alt })).item,
        update: async (hash: string, patch: Partial<Pick<MediaItem, 'alt' | 'credit' | 'sourceUrl'>>) =>
          (await call<{ item: MediaItem }>(`/api/blog/admin/media/${hash}`, 'PATCH', patch)).item,
        remove: async (hash: string) => call<{ ok: boolean }>(`/api/blog/admin/media/${hash}`, 'DELETE'),
        /** upload é multipart: não passa pelo helper JSON */
        upload: async (file: File, alt = ''): Promise<MediaItem> => {
          const form = new FormData()
          form.append('file', file)
          form.append('alt', alt)
          const res = await fetch('/api/blog/admin/media/upload', {
            method: 'POST',
            headers: await credentials(getToken, getProof),
            body: form,
          })
          const body = await res.json().catch(() => ({}))
          if (!res.ok) throw new ApiError((body as { error?: string }).error || `HTTP ${res.status}`, res.status)
          return (body as { item: MediaItem }).item
        },
      },
      publish: async (id: string) =>
        (await call<{ post: Post }>(`/api/blog/admin/posts/${id}/publish`, 'POST')).post,
      unpublish: async (id: string) =>
        (await call<{ post: Post }>(`/api/blog/admin/posts/${id}/unpublish`, 'POST')).post,
      schedule: async (id: string, when: Date) =>
        (await call<{ post: Post }>(`/api/blog/admin/posts/${id}/schedule`, 'POST', { when: when.toISOString() })).post,
      remove: async (id: string) => call<{ ok: boolean }>(`/api/blog/admin/posts/${id}`, 'DELETE'),
    }
  },
}
