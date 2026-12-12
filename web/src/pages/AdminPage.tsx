import { useCallback, useEffect, useMemo, useState } from 'react'
import { blogApi, ApiError } from '../blog/api'
import type { BlogConfig, LinkedInStatus, Post } from '../blog/types'
import { PostEditor } from './admin/PostEditor'
import { ConfigPanel } from './admin/ConfigPanel'
import { PostList } from './admin/PostList'
import { PostPreview } from './admin/PostPreview'
import { MediaPage } from './admin/MediaPage'
import { LinkedInPanel } from './admin/LinkedInPanel'
import { LinkedInAlert } from './admin/LinkedInAlert'
import { ImagePicker } from './admin/ImagePicker'
import { TopicComposer } from './admin/TopicComposer'
import { ReflectionComposer } from './admin/ReflectionComposer'
import { appCheckToken, idToken, signInWithGoogle, signOutUser, watchUser } from '../lib/firebase'
import { DISCARD_QUESTION, deleteQuestion, hasUnsavedChanges, linkedinShareQuestion } from '../blog/editing'
import { adminPath, parseAdminPath, readStashedPreview, resolvePreview, stashPreview, type AdminTab as Tab, type AdminView } from './admin/adminRoute'
type Session = { email: string } | null

/**
 * Painel do blog em /admin.
 *
 * A tela só esconde botões; quem autoriza de verdade é o backend, que confere o
 * ID token contra a allowlist. Por isso aqui não há checagem de e-mail: entrar
 * com outra conta Google mostra o painel vazio e toda ação volta 401 — e é assim
 * que tem de ser, porque validação no cliente não vale nada.
 */
export function AdminPage() {
  const [session, setSession] = useState<Session | undefined>(undefined)
  // A URL é quem diz a tela: refresh volta ao mesmo lugar, voltar/avançar anda entre telas.
  const [view, setView] = useState<AdminView>(() => parseAdminPath(window.location.pathname))
  const tab = view.tab
  const [loaded, setLoaded] = useState(false)
  const [posts, setPosts] = useState<Post[]>([])
  const [config, setConfig] = useState<BlogConfig | null>(null)
  const [editing, setEditing] = useState<Post | null>(null)
  const [saved, setSaved] = useState<Post | null>(null)
  const [pickingCover, setPickingCover] = useState(false)
  const [creating, setCreating] = useState(false)
  const [togglingId, setTogglingId] = useState<string | null>(null)
  const [research, setResearch] = useState(true)
  const [busy, setBusy] = useState<string | null>(null)
  const [message, setMessage] = useState<{ kind: 'ok' | 'erro'; text: string } | null>(null)
  const [topic, setTopic] = useState('')
  const [linkedin, setLinkedin] = useState<LinkedInStatus | null>(null)

  const api = useMemo(() => blogApi.admin(idToken, appCheckToken), [])

  // `editing` é a cópia de trabalho; `saved`, a última versão que o servidor confirmou.
  const dirty = !!editing && !!saved && hasUnsavedChanges(editing, saved)

  useEffect(() => {
    if (!dirty) return
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault() }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [dirty])

  useEffect(() => {
    document.title = 'Painel do blog — Rodrigo Matheus'
    // o callback do LinkedIn devolve o navegador para cá; sem isso a volta é muda
    if (new URLSearchParams(window.location.search).get('linkedin') === 'ok') {
      setView({ tab: 'config', editId: null, previewId: null })
      setMessage({ kind: 'ok', text: 'Conta do LinkedIn conectada.' })
      window.history.replaceState(null, '', '/admin/configuracao')
    }
    return watchUser((user) => setSession(user ? { email: user.email ?? '' } : null))
  }, [])

  const run = useCallback(async (key: string, fn: () => Promise<void>, ok?: string) => {
    setBusy(key); setMessage(null)
    try {
      await fn()
      if (ok) setMessage({ kind: 'ok', text: ok })
    } catch (err) {
      const text = err instanceof ApiError && err.status === 401
        ? 'Sessão expirada ou conta sem permissão. Entre novamente.'
        : (err as Error).message
      setMessage({ kind: 'erro', text })
    } finally {
      setBusy(null)
    }
  }, [])

  const reload = useCallback(async () => {
    const [list, cfg] = await Promise.all([api.list(), api.config()])
    setPosts(list); setConfig(cfg); setLoaded(true)
  }, [api])

  const go = useCallback((next: AdminView) => {
    const path = adminPath(next)
    if (path !== window.location.pathname) window.history.pushState(null, '', path)
    setView(next)
  }, [])

  // Voltar/avançar do navegador. Sair do editor com texto não salvo pergunta, igual aos botões.
  useEffect(() => {
    const onPop = () => {
      const next = parseAdminPath(window.location.pathname)
      if (dirty && editing && next.editId !== editing.id && !confirm(DISCARD_QUESTION)) {
        window.history.pushState(null, '', adminPath(view))
        return
      }
      setView(next)
      if (!next.editId) { setEditing(null); setSaved(null) }
    }
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [dirty, editing, view])

  // Chegou por /admin/editar/<id> (refresh, link, avançar): abre o post assim que a lista chega.
  useEffect(() => {
    if (!view.editId || !loaded || editing?.id === view.editId) return
    const found = posts.find((p) => p.id === view.editId)
    if (found) { setEditing(found); setSaved(found); return }
    setMessage({ kind: 'erro', text: 'Post não encontrado — talvez tenha sido excluído.' })
    window.history.replaceState(null, '', '/admin')
    setView({ tab: 'posts', editId: null, previewId: null })
  }, [view.editId, loaded, posts, editing])

  /** Uma leitura só do LinkedIn alimenta a faixa de aviso E o painel de configuração. */
  const refreshLinkedin = useCallback(() => {
    api.linkedin.status().then(setLinkedin).catch(() => setLinkedin(null))
  }, [api])

  const connectLinkedin = useCallback(async () => {
    try {
      window.location.href = await api.linkedin.connect()
    } catch (err) {
      setMessage({ kind: 'erro', text: (err as Error).message })
    }
  }, [api])

  useEffect(() => { if (session) refreshLinkedin() }, [session, refreshLinkedin])

  useEffect(() => {
    if (session) void run('load', reload)
  }, [session, run, reload])

  if (session === undefined) {
    return <Shell><p className="text-muted text-[13px]">Verificando sessão…</p></Shell>
  }

  if (session === null) {
    return (
      <Shell>
        <div className="panel hud-frame p-8 md:p-10 max-w-md mx-auto text-center grid gap-5">
          <div>
            <div className="font-display font-bold tracking-[.2em] text-heading text-[13px]">PAINEL DO BLOG</div>
            <p className="text-[13px] text-muted mt-2">Acesso restrito ao dono do site.</p>
          </div>
          <button type="button" onClick={() => run('login', async () => { await signInWithGoogle() })}
                  disabled={busy === 'login'}
                  className="cta cta-primary !py-3 font-display font-semibold text-[12px] uppercase tracking-wider">
            {busy === 'login' ? 'abrindo…' : 'entrar com Google'}
          </button>
          {message && <p className="text-[12px] text-red">{message.text}</p>}
        </div>
      </Shell>
    )
  }

  const open = (post: Post) => { setEditing(post); setSaved(post); go({ tab: 'posts', editId: post.id, previewId: null }) }
  const closeEditor = () => { setEditing(null); setSaved(null); go({ tab: 'posts', editId: null, previewId: null }) }

  // /admin/visualizar/<id>: a prévia abre sozinha numa aba própria (o editor fica na outra).
  if (view.previewId) {
    const id = view.previewId
    const post = resolvePreview(posts.find((p) => p.id === id), readStashedPreview<Post>(id))
    if (!post) {
      return <Shell><p className="text-muted text-[13px]">{loaded ? 'Post não encontrado.' : 'Carregando prévia…'}</p></Shell>
    }
    return <PostPreview post={post} onClose={() => { window.close(); go({ tab: 'posts', editId: id, previewId: null }) }} />
  }

  /**
   * Resposta do servidor entra na lista e na base do editor. `keepDraft` preserva o texto
   * ainda não salvo: capa, fila do LinkedIn e afins não mexem no texto, então não podem
   * apagar o que o autor está digitando.
   */
  const applyServer = (server: Post, keepDraft = false) => {
    setPosts((all) => all.map((p) => (p.id === server.id ? server : p)))
    setSaved((s) => (s && s.id === server.id ? server : s))
    setEditing((cur) => {
      if (!cur || cur.id !== server.id) return cur
      return keepDraft ? { ...server, i18n: cur.i18n, tags: cur.tags } : server
    })
  }

  const persist = async () => {
    if (!editing) return
    applyServer(await api.update(editing.id, { i18n: editing.i18n, tags: editing.tags }))
  }

  /** Ação que mexe no que vai ao ar: grava o texto antes, para o leitor ver o que o autor vê. */
  const afterSaving = (fn: (id: string) => Promise<Post>) => async () => {
    if (!editing) return
    if (dirty) await persist()
    applyServer(await fn(editing.id))
  }

  const shareLinkedin = (post: Post) => {
    if (!confirm(linkedinShareQuestion(post))) return
    setTogglingId(post.id)
    void run('linkedin', async () => {
      if (editing?.id === post.id && dirty) await persist()
      applyServer(await api.shareToLinkedin(post.id))
    }, 'Publicado no LinkedIn.').finally(() => setTogglingId(null))
  }

  const removePost = (post: Post) => {
    if (!confirm(deleteQuestion(post))) return
    setTogglingId(post.id)
    void run('delete', async () => {
      await api.remove(post.id)
      setPosts((all) => all.filter((p) => p.id !== post.id))
      if (editing?.id === post.id) closeEditor()
    }, 'Post excluído.').finally(() => setTogglingId(null))
  }

  const switchTab = (t: Tab) => {
    if (dirty && !confirm(DISCARD_QUESTION)) return
    setEditing(null); setSaved(null)
    go({ tab: t, editId: null, previewId: null })
  }

  return (
    <Shell>
      <div className="flex items-center justify-between gap-3 flex-wrap mb-6">
        <div className="flex gap-1">
          {(['posts', 'media', 'config'] as Tab[]).map((t) => (
            <button key={t} type="button" onClick={() => switchTab(t)} aria-pressed={tab === t}
                    className="toggle-chip !h-9 !px-4 uppercase font-display font-semibold tracking-wider">
              {t === 'posts' ? 'posts' : t === 'media' ? 'mídia' : 'configuração'}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-3">
          <span className="font-mono text-[11px] text-muted">{session.email}</span>
          <button type="button" onClick={() => signOutUser()} className="chip !h-8 font-display font-semibold text-[11px] uppercase tracking-wider">sair</button>
        </div>
      </div>

      {config && (
        <div className="mb-5">
          <LinkedInAlert status={linkedin} sharingEnabled={config.linkedin_enabled}
                         onReconnect={connectLinkedin} />
        </div>
      )}

      {message && (
        <p className={`panel p-3 mb-5 text-[13px] ${message.kind === 'erro' ? 'text-red' : 'text-heading'}`} role="status">
          {message.text}
        </p>
      )}

      {tab === 'media' && <MediaPage api={api.media} />}

      {tab === 'config' && config && (
        <div className="grid gap-5">
          <ConfigPanel config={config} busy={busy === 'config'}
                       onSave={(patch) => run('config', async () => { setConfig(await api.saveConfig(patch)) }, 'Configuração salva.')} />
          <LinkedInPanel config={config} api={api.linkedin} busy={busy === 'config'}
                         status={linkedin} onRefresh={refreshLinkedin} onConnect={connectLinkedin}
                         onSave={(patch) => run('config', async () => { setConfig(await api.saveConfig(patch)) }, 'Agenda do LinkedIn salva.')}
                         onMessage={(kind, text) => setMessage({ kind, text })} />
        </div>
      )}

      {tab === 'posts' && editing && (
        <PostEditor
          post={editing}
          busy={busy}
          dirty={dirty}
          onChange={setEditing}
          onClose={closeEditor}
          onPreview={() => stashPreview(editing)}
          onSave={() => run('save', persist, 'Post salvo.')}
          onRevise={(instruction) => run('revise', afterSaving((id) => api.revise(id, instruction)), 'Post reescrito pela IA.')}
          onCover={(prompt) => run('cover', async () => { applyServer(await api.cover(editing.id, prompt), true) }, 'Capa nova gerada.')}
          onEditCover={(instruction) => run('cover', async () => {
            applyServer(await api.editCover(editing.id, instruction), true)
          }, 'Capa editada pela IA.')}
          onToggleLinkedin={() => run('linkedin', async () => {
            applyServer(await api.update(editing.id, { linkedinEnabled: editing.linkedinEnabled === false }), true)
          })}
          onShareLinkedin={() => shareLinkedin(editing)}
          onRedoClip={(instruction) => run('clip', async () => {
            if (dirty) await persist()
            applyServer(await api.redoClip(editing.id, instruction))
          }, 'Pedido enviado: o Mac vai buscar outro vídeo.')}
          onPickCover={() => setPickingCover(true)}
          onClearCover={() => run('cover', async () => { applyServer(await api.setCover(editing.id, null), true) }, 'Capa removida.')}
          onPublish={() => run('publish', afterSaving((id) => api.publish(id)), 'No ar.')}
          onUnpublish={() => run('publish', afterSaving((id) => api.unpublish(id)), 'Fora do ar.')}
          onSchedule={(when) => run('schedule', afterSaving((id) => api.schedule(id, when)), 'Agendado.')}
          onDelete={() => removePost(editing)}
        />
      )}

      {tab === 'posts' && !editing && view.editId && <p className="text-muted text-[13px]">Carregando post…</p>}

      {tab === 'posts' && !editing && !view.editId && (
        <>
          <div className="panel mb-6">
            <button type="button" aria-expanded={creating} aria-controls="criar-post"
                    onClick={() => setCreating((open) => !open)}
                    className="w-full flex items-center justify-between gap-3 p-5 text-left cursor-pointer">
              <span className="font-display font-semibold text-[13px] uppercase tracking-wider text-heading">Criar post</span>
              <span aria-hidden="true" className="font-mono text-[16px] text-muted leading-none">{creating ? '−' : '+'}</span>
            </button>
            <div id="criar-post" hidden={!creating} className="px-5 pb-5 grid gap-5 border-t border-line pt-5">
            {/* Três caminhos: o robô escolhe a notícia da vez, o autor escolhe o tema, ou o autor aponta uma notícia. */}
            <div className="grid gap-2">
              <div>
                <span className="field-label !mb-0">Escrever a partir das últimas notícias</span>
                <p className="text-[11.5px] text-muted mt-1 leading-relaxed">
                  O robô pega o próximo assunto vigiado, busca o que saiu de novo no Brasil e escreve.
                </p>
              </div>
              <button type="button" disabled={busy !== null}
                      className="cta cta-primary !py-3 !px-5 font-display font-semibold text-[12px] uppercase tracking-wider w-full sm:w-fit"
                      onClick={() => run('generate', async () => {
                        const post = await api.generate('', true)
                        setPosts((all) => [post, ...all]); open(post)
                      }, 'Post escrito a partir das notícias.')}>
                {busy === 'generate' ? 'escrevendo…' : 'gerar das últimas notícias'}
              </button>
            </div>

            <div className="pt-4 border-t border-line">
              <TopicComposer busy={busy === 'generate'}
                             onWrite={(tema) => void run('generate', async () => {
                               const post = await api.generateFromTopic(tema)
                               setPosts((all) => [post, ...all]); open(post)
                             }, 'Post escrito a partir da pesquisa.')} />
            </div>

            <div className="pt-4 border-t border-line">
              <ReflectionComposer busy={busy === 'generate'}
                                  onWrite={(tema, comCapa) => void run('generate', async () => {
                                    const post = await api.generateReflection(tema, comCapa)
                                    setPosts((all) => [post, ...all]); open(post)
                                  }, 'Reflexão escrita.')} />
            </div>

            <div className="grid gap-2 pt-4 border-t border-line">
              <div>
                <label className="field-label !mb-0" htmlFor="novo-tema">A partir de uma notícia específica</label>
                <p className="text-[11.5px] text-muted mt-1 leading-relaxed">
                  Cole o <strong>link</strong> da matéria — ela vira a fonte, e só ela — ou descreva a notícia,
                  que o robô procura entre as últimas da semana.
                </p>
              </div>
              <input id="novo-tema" className="field" value={topic} onChange={(e) => setTopic(e.target.value)}
                     placeholder="https://… ou “apagão em datacenter no Brasil”" />
              <label className="flex items-center gap-2 cursor-pointer text-[12px] text-muted">
                <input type="checkbox" checked={research} onChange={(e) => setResearch(e.target.checked)} />
                pesquisar na internet (desmarcado, escreve a partir do seu currículo)
              </label>
              <div className="flex flex-wrap gap-2">
                <button type="button" disabled={busy !== null || !topic.trim()}
                        className="cta cta-primary !py-3 !px-5 font-display font-semibold text-[12px] uppercase tracking-wider"
                        onClick={() => run('generate', async () => {
                          const post = await api.generate(topic, research)
                          setPosts((all) => [post, ...all]); open(post); setTopic('')
                        }, 'Post escrito.')}>
                  {busy === 'generate' ? 'escrevendo…' : 'escrever sobre isto'}
                </button>
                <button type="button" disabled={busy !== null}
                        className="cta !py-3 !px-5 font-display font-semibold text-[12px] uppercase tracking-wider"
                        onClick={() => run('create', async () => {
                          const post = await api.create({
                            slugBase: 'rascunho', tags: [],
                            i18n: { pt: { title: '', excerpt: '', sections: [{ heading: '', paragraphs: [''] }] },
                                    en: { title: '', excerpt: '', sections: [{ heading: '', paragraphs: [''] }] } },
                          })
                          setPosts((all) => [post, ...all]); open(post)
                        })}>
                  em branco
                </button>
              </div>
            </div>
            </div>
          </div>

          {busy === 'load' && <p className="text-muted text-[13px]">Carregando…</p>}
          {busy !== 'load' && posts.length === 0 && <p className="panel p-8 text-center text-muted text-[14px]">Nenhum post ainda.</p>}

          <PostList posts={posts} onPreview={stashPreview} onEdit={open} busyId={togglingId}
                    onTogglePublish={(post) => {
                      setTogglingId(post.id)
                      void run('publish', async () => {
                        applyServer(post.status === 'published' ? await api.unpublish(post.id) : await api.publish(post.id))
                      }, post.status === 'published' ? 'Post fora do ar.' : 'Post no ar.')
                        .finally(() => setTogglingId(null))
                    }}
                    onShareLinkedin={shareLinkedin}
                    onDelete={removePost}
                    onToggleLinkedin={(post) => {
                      setTogglingId(post.id)
                      void run('linkedin', async () => {
                        applyServer(await api.update(post.id, { linkedinEnabled: post.linkedinEnabled === false }))
                      }).finally(() => setTogglingId(null))
                    }} />
        </>
      )}
      {pickingCover && editing && (
        <ImagePicker api={api.media} onClose={() => setPickingCover(false)}
                     onPick={(item) => {
                       setPickingCover(false)
                       void run('cover', async () => { applyServer(await api.setCover(editing.id, item.hash), true) }, 'Capa escolhida.')
                     }} />
      )}
    </Shell>
  )
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <div className="section relative z-10 w-[min(var(--max),94vw)] mx-auto py-10 md:py-14 min-h-[70svh]">
      {children}
    </div>
  )
}
