'use client'
import React, { useEffect, useMemo, useRef, useState } from 'react'
import {
  Banner,
  Button,
  Collapse,
  Divider,
  Form,
  Modal,
  Notification,
  Space,
  Tag,
  Toast,
  Typography,
  useFormApi,
} from '@douyinfe/semi-ui'
import { IconRefresh, IconSend } from '@douyinfe/semi-icons'
import { fetcher, sendRequest } from '../../lib/api-streamer'

type Props = {
  entity: any
  list: any
  initValues?: Record<string, any>
  isOverride?: boolean
}

type YoutubeToolsStatus = {
  current_version: string
  current_ejs_version: string
  builtin_version: string
  source: 'builtin' | 'override'
  tools_dir?: string
  detected_system_runtimes?: Record<
    string,
    { path: string; version: string; source: string; supported?: boolean; min_version?: string }
  >
  managed_downloads?: {
    deno: boolean
    bgutil_rs: boolean
    bgutil_deno: boolean
  }
  deferred_update_error?: string | null
}

type YtDlpCheckResult = YoutubeToolsStatus & {
  latest_version: string
  latest_ejs_version: string
  has_update: boolean
}

function extractErrorMessage(err: any): string {
  const raw = err?.message || String(err || '未知错误')
  try {
    const parsed = JSON.parse(raw)
    if (parsed && typeof parsed.error === 'string' && parsed.error.trim()) {
      return parsed.error
    }
    if (parsed && typeof parsed.message === 'string' && parsed.message.trim()) {
      return parsed.message
    }
  } catch {
    // 非 JSON 错误文本直接返回
  }
  return raw
}

const YouTube: React.FC<Props> = props => {
  const { entity, initValues, isOverride } = props
  const formApi = useFormApi()
  const [toolsStatus, setToolsStatus] = useState<YoutubeToolsStatus | null>(null)
  const [statusLoading, setStatusLoading] = useState(!isOverride)
  const [checkingUpdate, setCheckingUpdate] = useState(false)
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [updatingYtDlp, setUpdatingYtDlp] = useState(false)
  const [upstreamModels, setUpstreamModels] = useState<string[]>([])
  const [modelSearchQuery, setModelSearchQuery] = useState('')
  const [fetchingModels, setFetchingModels] = useState(false)
  const [testingTranslate, setTestingTranslate] = useState(false)
  const [showAdvancedTranslateOverride, setShowAdvancedTranslateOverride] = useState(
    Boolean(
      isOverride &&
        (initValues?.title_translate_api_base || initValues?.title_translate_api_key)
    )
  )
  const statusSeqRef = useRef(0)
  const modelsFetchSeqRef = useRef(0)

  const invalidateFetchedModels = () => {
    modelsFetchSeqRef.current += 1
    setUpstreamModels([])
    setModelSearchQuery('')
  }

  const filteredUpstreamModels = useMemo(() => {
    const q = modelSearchQuery.trim().toLowerCase()
    if (!q) return upstreamModels
    return upstreamModels.filter(item => item.toLowerCase().includes(q))
  }, [upstreamModels, modelSearchQuery])

  useEffect(() => {
    if (initValues) {
      Object.entries(initValues).forEach(([key, value]) => {
        if (isOverride && key === 'title_translate_enabled' && typeof value === 'boolean') {
          formApi.setValue(key, value ? 'true' : 'false')
        } else {
          formApi.setValue(key, value)
        }
      })
      if (isOverride && (initValues.title_translate_api_base || initValues.title_translate_api_key)) {
        setShowAdvancedTranslateOverride(true)
      }
    }
  }, [initValues, formApi, isOverride])

  const validateTranslateRequired = (label: string) => (val: unknown) => {
    if (isOverride) return ''
    if (!formApi.getValue('title_translate_enabled')) {
      return ''
    }
    if (typeof val !== 'string' || !val.trim()) {
      return `开启标题翻译时必须填写${label}`
    }
    return ''
  }

  const handleFetchTranslateModels = async () => {
    if (fetchingModels) return
    const values = formApi.getValues() || {}
    const payload: Record<string, any> = {
      title_translate_api_base: values.title_translate_api_base,
      title_translate_api_key: values.title_translate_api_key,
      title_translate_timeout: values.title_translate_timeout,
    }
    if (isOverride && entity?.id != null) {
      payload.streamer_id = entity.id
    }
    if (!isOverride) {
      formApi.setError('title_translate_api_base', '')
      if (typeof payload.title_translate_api_base !== 'string' || !payload.title_translate_api_base.trim()) {
        formApi.setError('title_translate_api_base', '请先填写 API Base URL')
        Toast.warning('请先填写 API Base URL（例如 https://api.openai.com/v1）')
        return
      }
    }
    const seq = ++modelsFetchSeqRef.current
    const reqBase = String(payload.title_translate_api_base ?? '').trim()
    const reqKey = String(payload.title_translate_api_key ?? '').trim()
    setFetchingModels(true)
    try {
      const res = await sendRequest('/v1/title-translate/models', { arg: payload })
      const latestValues = formApi.getValues() || {}
      const latestBase = String(latestValues.title_translate_api_base ?? '').trim()
      const latestKey = String(latestValues.title_translate_api_key ?? '').trim()
      if (seq !== modelsFetchSeqRef.current || latestBase !== reqBase || latestKey !== reqKey) {
        return
      }
      const models: string[] = Array.isArray(res?.models) ? res.models : []
      setUpstreamModels(models)
      setModelSearchQuery('')
      if (models.length === 0) {
        Toast.warning('已连接上游接口，但未返回任何模型，可直接在输入框手动填写模型名')
      } else {
        Toast.success(`已获取 ${models.length} 个上游模型，可下拉选择或继续手动输入`)
      }
    } catch (err: any) {
      if (seq !== modelsFetchSeqRef.current) {
        return
      }
      Notification.error({
        title: '获取上游模型列表失败',
        content: (
          <Typography style={{ maxWidth: 450 }}>
            {extractErrorMessage(err)}
          </Typography>
        ),
        style: { width: 'min-content' },
      })
    } finally {
      if (seq === modelsFetchSeqRef.current) {
        setFetchingModels(false)
      }
    }
  }

  const handleTestTitleTranslate = async () => {
    if (testingTranslate) return
    const values = formApi.getValues() || {}
    const payload: Record<string, any> = {
      title_translate_api_base: values.title_translate_api_base,
      title_translate_api_key: values.title_translate_api_key,
      title_translate_model: values.title_translate_model,
      title_translate_prompt: values.title_translate_prompt,
      title_translate_timeout: values.title_translate_timeout,
    }
    formApi.setError('title_translate_api_base', '')
    formApi.setError('title_translate_model', '')
    const missing: string[] = []
    if (typeof payload.title_translate_api_base !== 'string' || !payload.title_translate_api_base.trim()) {
      formApi.setError('title_translate_api_base', '请填写 API Base URL')
      missing.push('API Base URL')
    }
    if (typeof payload.title_translate_model !== 'string' || !payload.title_translate_model.trim()) {
      formApi.setError('title_translate_model', '请填写或选择模型名称')
      missing.push('模型名称')
    }
    if (missing.length > 0) {
      Toast.warning(`请先填写完整配置：${missing.join('、')}`)
      return
    }
    setTestingTranslate(true)
    try {
      const res = await sendRequest('/v1/title-translate/test', { arg: payload })
      Notification.success({
        title: `标题翻译连通性测试成功（${res?.elapsed_ms ?? '-'}ms）`,
        content: (
          <div style={{ maxWidth: 460, lineHeight: 1.6 }}>
            <div>
              <b>测试模型：</b>
              {res?.model || payload.title_translate_model}
            </div>
            <div>
              <b>翻译结果：</b>
              {res?.translated_title || res?.message}
            </div>
          </div>
        ),
        duration: 6,
      })
    } catch (err: any) {
      Notification.error({
        title: '标题翻译连通性测试失败',
        content: (
          <Typography style={{ maxWidth: 450 }}>
            {extractErrorMessage(err)}
          </Typography>
        ),
        style: { width: 'min-content' },
      })
    } finally {
      setTestingTranslate(false)
    }
  }

  useEffect(() => {
    if (isOverride) return
    let active = true
    const seq = ++statusSeqRef.current
    setStatusLoading(true)
    fetcher('/v1/youtube/tools/status')
      .then((res: YoutubeToolsStatus) => {
        if (!active) return
        if (seq === statusSeqRef.current) {
          setToolsStatus(res)
        } else {
          // Preserve newer version fields from check-update while backfilling runtime metadata
          setToolsStatus(prev => (
            prev
              ? {
                  ...res,
                  ...prev,
                  detected_system_runtimes: prev.detected_system_runtimes ?? res.detected_system_runtimes,
                  managed_downloads: prev.managed_downloads ?? res.managed_downloads,
                  tools_dir: prev.tools_dir ?? res.tools_dir,
                }
              : res
          ))
        }
      })
      .catch(() => {
        // 忽略首次加载失败，不阻塞设置表单渲染
      })
      .finally(() => {
        if (active) setStatusLoading(false)
      })
    return () => {
      active = false
    }
  }, [isOverride])

  const refreshToolsStatus = async () => {
    const seq = ++statusSeqRef.current
    try {
      const res: YoutubeToolsStatus = await fetcher('/v1/youtube/tools/status')
      if (seq === statusSeqRef.current) {
        setToolsStatus(res)
        setStatusLoading(false)
      }
    } catch {
      // ignore
    }
  }

  const performYtDlpUpdate = async (proxyValue: string) => {
    setUpdatingYtDlp(true)
    try {
      const res = await sendRequest('/v1/youtube/yt-dlp/update', {
        arg: { proxy: proxyValue },
      })
      Notification.success({
        title: 'yt-dlp 更新完成',
        content: res?.message || `已更新至 ${res?.current_version || '最新版本'}`,
        duration: 5,
      })
      await refreshToolsStatus()
    } catch (err: any) {
      Notification.error({
        title: 'yt-dlp 更新失败',
        content: extractErrorMessage(err),
        duration: 6,
      })
    } finally {
      setUpdatingYtDlp(false)
      setConfirmOpen(false)
    }
  }

  const handleCheckYtDlpUpdate = async () => {
    if (checkingUpdate || updatingYtDlp || confirmOpen) return
    setCheckingUpdate(true)
    const proxyValue = String(formApi.getValue('youtube_tool_proxy') || '').trim()
    const seq = ++statusSeqRef.current
    try {
      const res: YtDlpCheckResult = await sendRequest('/v1/youtube/yt-dlp/check-update', {
        arg: { proxy: proxyValue },
      })
      if (seq === statusSeqRef.current) {
        setToolsStatus(prev => (prev ? { ...prev, ...res } : res))
        setStatusLoading(false)
      }
      if (!res.has_update) {
        Notification.success({
          title: 'yt-dlp 已是最新',
          content: `当前版本 ${res.current_version}（yt-dlp-ejs ${res.current_ejs_version || '内置/自动'}），无需更新。`,
          duration: 4,
        })
        return
      }
      setConfirmOpen(true)
      Modal.confirm({
        title: '发现 yt-dlp 新版本，是否立即更新？',
        content: (
          <div style={{ lineHeight: 1.7 }}>
            <div>
              当前版本：<b>{res.current_version}</b>
              {res.current_ejs_version ? `（yt-dlp-ejs ${res.current_ejs_version}）` : ''}
            </div>
            <div>
              最新版本：<b>{res.latest_version}</b>
              {res.latest_ejs_version ? `（同步更新 yt-dlp-ejs ${res.latest_ejs_version}）` : ''}
            </div>
            <div style={{ marginTop: 8, color: 'var(--semi-color-text-2)', fontSize: 13 }}>
              更新包将隔离下载到 <code>./data/youtube_tools/yt-dlp/</code>，不写入系统目录。
              后续 <code>biliup</code> 发版升级时会自动对比版本号择优加载并清理旧缓存，不会产生安装冲突。
            </div>
          </div>
        ),
        okText: '立即更新',
        cancelText: '暂不更新',
        onOk: () => performYtDlpUpdate(proxyValue),
        onCancel: () => setConfirmOpen(false),
        afterClose: () => setConfirmOpen(false),
      })
    } catch (err: any) {
      Notification.error({
        title: '检查 yt-dlp 更新失败',
        content: extractErrorMessage(err),
        duration: 6,
      })
    } finally {
      setCheckingUpdate(false)
    }
  }

  const detectedRuntimeEntries = Object.entries(toolsStatus?.detected_system_runtimes || {})

  return (
    <>
      <Collapse.Panel header="YouTube" itemKey="youtube">
        {!isOverride && (
          <div
            style={{
              marginBottom: 16,
              padding: '12px 14px',
              borderRadius: 6,
              border: '1px solid var(--semi-color-border)',
              backgroundColor: 'var(--semi-color-fill-0)',
            }}
          >
            <div
              style={{
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'space-between',
                flexWrap: 'wrap',
                gap: 8,
              }}
            >
              <div>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>
                  yt-dlp 与 JS 挑战组件状态
                </div>
                <Space wrap spacing="tight">
                  {statusLoading ? (
                    <Tag color="grey">正在读取工具状态...</Tag>
                  ) : toolsStatus ? (
                    <>
                      <Tag color="blue">
                        yt-dlp: {toolsStatus.current_version}
                        {toolsStatus.source === 'override' ? '（本地更新版）' : '（内置）'}
                      </Tag>
                      {toolsStatus.current_ejs_version && (
                        <Tag color="cyan">yt-dlp-ejs: {toolsStatus.current_ejs_version}</Tag>
                      )}
                      {toolsStatus.detected_system_runtimes &&
                        (detectedRuntimeEntries.length > 0 ? (
                          detectedRuntimeEntries.map(([name, info]) => {
                            if (info.supported !== false) {
                              return (
                                <Tag key={name} color="green">
                                  可复用系统 {name}
                                  {info.version ? ` (${info.version})` : ''}
                                </Tag>
                              )
                            }
                            const versionDetail = [
                              info.version || '',
                              info.min_version ? `需 >=${info.min_version}` : '',
                            ]
                              .filter(Boolean)
                              .join('，')
                            return (
                              <Tag key={name} color="orange">
                                {info.version ? `系统 ${name} 版本过低` : `系统 ${name} 版本无法识别`}
                                {versionDetail ? `（${versionDetail}）` : ''}
                              </Tag>
                            )
                          })
                        ) : (
                          <Tag color="grey">未检测到系统 Deno / Node / Bun</Tag>
                        ))}
                    </>
                  ) : (
                    <Tag color="grey">状态暂不可用</Tag>
                  )}
                </Space>
              </div>
              <Button
                theme="solid"
                type="primary"
                disabled={confirmOpen}
                loading={checkingUpdate || updatingYtDlp}
                onClick={handleCheckYtDlpUpdate}
              >
                {updatingYtDlp ? '正在更新 yt-dlp...' : '检查 yt-dlp 更新'}
              </Button>
            </div>
            {toolsStatus?.deferred_update_error && (
              <Banner
                type="warning"
                fullMode={false}
                bordered
                closeIcon={null}
                style={{ marginTop: 10 }}
                description={`上次延迟应用 yt-dlp 更新失败，已保留原版本：${toolsStatus.deferred_update_error}`}
              />
            )}
            <div style={{ marginTop: 8, fontSize: 12, color: 'var(--semi-color-text-2)', lineHeight: 1.6 }}>
              yt-dlp 需要随 YouTube 规则变动较频繁更新，点击检查并在确认后可一键同步更新 yt-dlp 及配套 yt-dlp-ejs（存放在{' '}
              <code>./data/youtube_tools/yt-dlp/</code>，不写入系统 <code>/usr</code>，与后续 biliup 发版升级零冲突）。
            </div>
          </div>
        )}
        <Form.Input
          field="user.youtube_cookie"
          extraText={
            <div style={{ fontSize: '14px' }}>
              使用Cookies登陆YouTube帐号，可用于下载会限、私享等未登录账号无法访问的内容。
              <br />
              <style></style>可以使用 Chrome 插件「Get cookies.txt」来生成txt文件，请使用 Netscape
              格式的 Cookies 文本路径。
            </div>
          }
          label="YouTube Cookie（youtube_cookie）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        {!isOverride && (
          <>
            <Form.Select
              field="youtube_ejs_runtime"
              initValue={
                entity && Object.prototype.hasOwnProperty.call(entity, 'youtube_ejs_runtime')
                  ? entity['youtube_ejs_runtime']
                  : 'auto'
              }
              label="YouTube JS 挑战解题引擎（youtube_ejs_runtime）"
              extraText={
                <div style={{ fontSize: '13px', lineHeight: 1.65 }}>
                  用于配合 <b>yt-dlp-ejs</b> 解决 YouTube 的 n 参数与签名 JS 挑战，避免限速、缺高画质或 403。
                  <br />
                  <b>• 优先复用原则</b>：如果当前 VPS/本机环境已安装 <b>Deno</b> 或 <b>Node.js / Bun</b>，将直接复用系统环境，<b>不会重复下载</b>；仅在缺失且选择 auto/deno 时，才会按需下载单文件 Deno 到 <code>./data/youtube_tools/deno/</code>（绝不写入系统 <code>/usr</code>）。
                  <br />
                  <b>• 方案 1：yt-dlp-ejs + Deno（官方默认推荐）</b> — 优点：yt-dlp 官方第一优先级、默认无文件/网络写入沙箱更安全、单文件二进制支持自动下载；缺点：单文件体积约 90–110 MB。
                  <br />
                  <b>• 方案 2：yt-dlp-ejs + Node.js / Bun</b> — 优点：宿主机已有 Node（&gt;=22）或 Bun（&gt;=1.2.11）时<b>零额外体积直接复用</b>、执行速度快；缺点：无默认沙箱隔离，且不自动下载整套 Node（需宿主机已安装或手动指定路径）。
                </div>
              }
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            >
              <Form.Select.Option value="auto">
                自动优先复用宿主机 Deno / Node / Bun，缺失时自动下载 Deno（auto，推荐）
              </Form.Select.Option>
              <Form.Select.Option value="deno">
                yt-dlp-ejs + Deno（优先复用系统 Deno，缺失自动下载至 biliup 目录）
              </Form.Select.Option>
              <Form.Select.Option value="node">
                yt-dlp-ejs + Node.js / Bun（仅复用宿主机已有 Node / Bun，不自动下载）
              </Form.Select.Option>
              <Form.Select.Option value="none">关闭（none，不注入 JS 运行时）</Form.Select.Option>
            </Form.Select>
            <Form.Input
              field="youtube_js_runtime_path"
              extraText="可选：手动指定本机 deno / node / bun 可执行文件绝对路径（留空则自动检测复用系统环境或 ./data/youtube_tools/）"
              label="自定义 JS 运行时路径（youtube_js_runtime_path）"
              placeholder="例如 /usr/local/bin/deno 或 C:\Program Files\nodejs\node.exe"
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            />
            <Form.Switch
              initValue={
                entity &&
                Object.prototype.hasOwnProperty.call(entity, 'youtube_ejs_remote_components')
                  ? entity['youtube_ejs_remote_components']
                  : true
              }
              field="youtube_ejs_remote_components"
              extraText="默认开启：允许 yt-dlp 在本地 yt-dlp-ejs 缺失或需要补齐时自动从 ejs:github 拉取对应版本解题脚本并缓存。"
              label="允许在线拉取 EJS 解题脚本（youtube_ejs_remote_components）"
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            />
            <Form.Select
              field="youtube_pot_provider"
              initValue={
                entity && Object.prototype.hasOwnProperty.call(entity, 'youtube_pot_provider')
                  ? entity['youtube_pot_provider']
                  : 'none'
              }
              label="YouTube BotGuard / PO Token 防风控服务（youtube_pot_provider）"
              extraText={
                <div style={{ fontSize: '13px', lineHeight: 1.65 }}>
                  用于解决机房 IP、高频抓取或无 Cookie 时的 <code>Sign in to confirm you&apos;re not a bot</code> 与 GVS PO Token 风控（此服务通常无需频繁更新）。
                  <br />
                  <b>• 设置生效与日志提示</b>：开启后，当调用 yt-dlp 下载/检测 YouTube 视频时，会在运行日志中明确显示下载、复用及启动了哪些服务；下载文件全部保存在 <code>./data/youtube_tools/</code>（不写入 VPS 的 <code>/usr</code>）。
                  <br />
                  <b>• Brainicism/bgutil-ytdlp-pot-provider（官方 Deno / Node 版）</b> — 优点：社区最成熟、跟进 YouTube BotGuard 变动最快，亦支持外部 Docker 容器独立部署；缺点：本地托管需依赖 Deno 并初始化依赖，常驻内存约百 MB 级。
                  <br />
                  <b>• jim60105/bgutil-ytdlp-pot-provider-rs（Rust 重写单文件版）</b> — 当前仍为 0.x 协议分支且需替换为独立的 yt-dlp 插件，与内置 Brainicism <code>bgutil-ytdlp-pot-provider 2.x</code> 插件命名空间及协议不兼容，已拦截自动启用；请改用上方的 <code>bgutil-deno</code> 或 <code>external</code> 方案。
                </div>
              }
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            >
              <Form.Select.Option value="none">关闭（none，默认，不启动后台服务）</Form.Select.Option>
              <Form.Select.Option value="bgutil-rs" disabled>
                jim60105/bgutil-ytdlp-pot-provider-rs（0.x 与内置 Brainicism 2.x 插件不兼容，已禁用）
              </Form.Select.Option>
              <Form.Select.Option value="bgutil-deno">
                Brainicism/bgutil-ytdlp-pot-provider（官方 Deno 版，自动下载并本地托管）
              </Form.Select.Option>
              <Form.Select.Option value="external">
                外部已有 PO Token HTTP 服务（例如独立部署的 Docker 容器）
              </Form.Select.Option>
            </Form.Select>
            <Form.Input
              field="youtube_pot_server_url"
              extraText="PO Token HTTP 服务地址（默认 http://127.0.0.1:4416）。选择 external 时填写外部服务地址；选择 bgutil-deno 时可借此自定义本地监听端口。"
              label="PO Token 服务地址（youtube_pot_server_url）"
              placeholder="http://127.0.0.1:4416"
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            />
            <Form.Input
              field="youtube_tool_proxy"
              extraText="可选：仅用于按需下载 Deno / bgutil 服务与检查更新 yt-dlp 时的代理地址（支持 http:// 或 socks5h://）；留空时自动跟随系统环境变量（HTTP_PROXY / HTTPS_PROXY / ALL_PROXY）。"
              label="YouTube 工具下载代理（youtube_tool_proxy）"
              placeholder="例如 http://127.0.0.1:7890 或 socks5h://127.0.0.1:10808"
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            />
            <Form.Input
              field="youtube_github_mirror"
              extraText="可选：GitHub Release 下载加速镜像前缀，用于加速拉取 Deno 与 bgutil 发行包；留空则直连 GitHub。"
              label="GitHub 下载加速前缀（youtube_github_mirror）"
              placeholder="例如 https://gh-proxy.com/"
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            />
          </>
        )}
        <Form.Switch
          initValue={
            isOverride
              ? initValues &&
                Object.prototype.hasOwnProperty.call(initValues, 'youtube_enable_download_live')
                ? initValues['youtube_enable_download_live']
                : undefined
              : entity && Object.prototype.hasOwnProperty.call(entity, 'youtube_enable_download_live')
                ? entity['youtube_enable_download_live']
                : true
          }
          field="youtube_enable_download_live"
          extraText="### 是否下载直播 默认开启
关闭后将忽略直播下载（可以下载回放） 避免网络被风控(有些网络只能下载回放无法下载直播)的时候还会尝试下载直播
大量下载时极易风控 如对实时性要求不高推荐关闭
一个人同时开启多个直播只能录制最新录制的那个
如果正在录制直播将无法下载回放
例如录制https://www.youtube.com/@NeneAmanoCh/streams，关闭后将忽略正在直播
"
          label="下载直播（youtube_enable_download_live）"
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Switch
          initValue={
            isOverride
              ? initValues &&
                Object.prototype.hasOwnProperty.call(initValues, 'youtube_enable_download_playback')
                ? initValues['youtube_enable_download_playback']
                : undefined
              : entity &&
                  Object.prototype.hasOwnProperty.call(entity, 'youtube_enable_download_playback')
                ? entity['youtube_enable_download_playback']
                : true
          }
          field="youtube_enable_download_playback"
          extraText="是否下载直播回放 默认开启
关闭后将忽略直播下载回放(不会影响正常的视频下载) 只想录制直播的可以开启
如果正在下载回放将无法录制直播
例如录制https://www.youtube.com/@NeneAmanoCh/streams，关闭后将忽略直播回放
"
          label="下载回放（youtube_enable_download_playback）"
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="youtube_after_date"
          extraText="仅下载该日期之后的视频,默认不限制"
          label="下载起始日期（youtube_after_date）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="youtube_before_date"
          extraText="仅下载该日期之前的视频（可与上面的youtube_after_date配合使用，构成指定下载范围区间）默认不限制"
          label="下载截止日期（youtube_before_date）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="youtube_max_videosize"
          extraText="限制单个视频的最大大小
默认不限制
直播无此功能
注意：此参数优先级高于分辨率设置，并且不包括音频部分的大小，仅仅只是视频部分的大小。
此功能在一部分视频上无法使用 推荐使用画质限制不开启此功能"
          label="视频大小上限（youtube_max_videosize）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.InputNumber
          field="youtube_max_resolution"
          extraText="设置偏好的YouTube下载最高纵向分辨率
默认不限制
可以用此限制画质
例如设置为1080最高只会下载1080P画质"
          label="视频分辨率上限（youtube_max_resolution）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="youtube_prefer_vcodec"
          label="偏好视频封装格式（youtube_prefer_vcodec）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="youtube_prefer_acodec"
          extraText="设置偏好的YouTube下载封装格式
默认不限制
请务必记得安装ffmpeg
如无特殊需求不建议筛选封装格式 特别是录制直播时 多数直播mp4都是不可用的
bilibili支持 mp4 mkv webm 无需筛选也能上传
支持同时添加多个编码，自动优选指定编码格式里最好的画质/音质版本。
视频：其中avc编码最高可以下载到1080p的内容，vp9最高可以下载到4k以及很少部分8k内容，av01画质不是所有视频都有，但是大部分8k视频的8k画质只有av01编码。
音频：其中opus编码最高48KHz采样，mp4a（AAC）最高44.1KHz采样，理论上来说opus音质会更好一些。
如需指定封装格式，请按以下推荐设置。mp4：avc+mp4a;av01+mp4a. mkv:vp9+mp4a,avc+opus. webm:av01+opus;vp9+opus."
          label="偏好音频封装格式（youtube_prefer_acodec）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Divider margin="16px" align="left">
          <span style={{ fontWeight: 600, fontSize: 14 }}>
            YouTube 标题自动翻译（OpenAI 兼容协议）
          </span>
        </Divider>
        {!isOverride ? (
          <>
            <Form.Switch
              field="title_translate_enabled"
              label="启用 YouTube 上传前标题自动翻译/精简（title_translate_enabled）"
              extraText={
                <div style={{ fontSize: '13px', lineHeight: 1.6 }}>
                  默认关闭，当前仅对 YouTube 视频生效。仅在上传前格式化标题阶段触发，不影响本地下载落盘文件名；翻译后会自动将原始外文标题前置写入视频简介（<code>原标题：...</code>），API 异常或超时时静默降级回退原标题，绝不阻塞投稿。
                </div>
              }
              onChange={checked => {
                if (!checked) {
                  formApi.setError('title_translate_api_base', '')
                  formApi.setError('title_translate_model', '')
                }
              }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
            />
            <Form.Input
              field="title_translate_api_base"
              label="API Base URL（title_translate_api_base）"
              placeholder="例如 https://api.openai.com/v1、https://api.deepseek.com/v1 或 http://127.0.0.1:11434/v1"
              extraText="兼容 OpenAI Chat Completions 协议（/v1/chat/completions），支持 OpenAI、DeepSeek、硅基流动、Gemini 兼容端点及本地 Ollama。"
              validate={validateTranslateRequired('API Base URL')}
              onChange={invalidateFetchedModels}
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
              showClear={true}
            />
            <Form.Input
              field="title_translate_api_key"
              mode="password"
              label="API Key（title_translate_api_key）"
              placeholder="本地 Ollama 等无需鉴权服务可留空；已保存密钥将脱敏显示"
              extraText="接口与页面均脱敏展示，日志严禁明文打印；保持脱敏占位符不变即可继续使用已保存密钥。"
              onChange={invalidateFetchedModels}
              style={{ width: '100%' }}
              fieldStyle={{
                alignSelf: 'stretch',
                padding: 0,
              }}
              showClear={true}
            />
          </>
        ) : (
          <Form.Select
            field="title_translate_enabled"
            label="单主播标题翻译开关（title_translate_enabled）"
            placeholder="留空继承全局设置"
            extraText="仅针对当前 YouTube 主播覆写开关，清空则继承全局配置。"
            style={{ width: '100%' }}
            fieldStyle={{
              alignSelf: 'stretch',
              padding: 0,
            }}
            showClear={true}
          >
            <Form.Select.Option value="true">强制开启（true）</Form.Select.Option>
            <Form.Select.Option value="false">强制关闭（false）</Form.Select.Option>
          </Form.Select>
        )}
        <Form.Select
          field="title_translate_mode"
          initValue={
            isOverride
              ? undefined
              : entity && Object.prototype.hasOwnProperty.call(entity, 'title_translate_mode')
                ? entity['title_translate_mode']
                : 'on_overflow'
          }
          label="触发模式（title_translate_mode）"
          placeholder={isOverride ? '留空继承全局设置' : 'on_overflow（默认）'}
          extraText="on_overflow：仅当拼接后的投稿标题超过 80 字符时翻译/精简；always：检测到外文标题（或超 80 字符）即翻译。"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        >
          <Form.Select.Option value="on_overflow">
            仅超 80 字时翻译/精简（on_overflow，默认）
          </Form.Select.Option>
          <Form.Select.Option value="always">
            检测到外文即翻译（always）
          </Form.Select.Option>
        </Form.Select>
        <div style={{ width: '100%' }}>
          <Form.AutoComplete
            field="title_translate_model"
            label="模型名称（title_translate_model）"
            placeholder={
              isOverride
                ? '留空继承全局模型，可手动输入或点击下方拉取上游列表'
                : '可直接输入模型名（如 gpt-4o-mini、deepseek-chat），或点击下方获取上游模型'
            }
            data={filteredUpstreamModels}
            onSearch={val => setModelSearchQuery(val)}
            onFocus={() => setModelSearchQuery('')}
            validate={validateTranslateRequired('模型名称')}
            emptyContent={
              upstreamModels.length > 0
                ? '无匹配模型，可直接保持当前输入'
                : '点击下方「获取模型列表」拉取上游可用模型，或直接打字输入'
            }
            style={{ width: '100%' }}
            fieldStyle={{
              alignSelf: 'stretch',
              padding: 0,
            }}
            showClear={true}
          />
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 10,
              flexWrap: 'wrap',
              marginTop: 6,
              marginBottom: 10,
            }}
          >
            <Button
              type="tertiary"
              size="small"
              icon={<IconRefresh />}
              loading={fetchingModels}
              onClick={handleFetchTranslateModels}
            >
              获取模型列表
            </Button>
            {!isOverride && (
              <Button
                type="secondary"
                size="small"
                icon={<IconSend />}
                loading={testingTranslate}
                onClick={handleTestTitleTranslate}
              >
                测试连通性
              </Button>
            )}
            <Typography.Text type="tertiary" style={{ fontSize: 12 }}>
              {upstreamModels.length > 0
                ? `已拉取 ${upstreamModels.length} 个模型，可在上方下拉选择或直接打字填写。`
                : '通过 GET /models 拉取上游模型；即使上游不支持也可直接手动输入模型名。'}
            </Typography.Text>
          </div>
        </div>
        <Form.InputNumber
          field="title_translate_timeout"
          label="请求超时时间（title_translate_timeout）"
          placeholder={isOverride ? '留空继承全局（默认 10s）' : '10'}
          suffix="s"
          min={1}
          max={300}
          step={1}
          extraText="单次翻译 API 请求超时时间（1~300 秒，默认 10 秒）。超时后自动降级回退原标题，不阻塞上传。"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.TextArea
          field="title_translate_prompt"
          label="自定义系统提示词（title_translate_prompt）"
          placeholder={
            isOverride
              ? '留空继承全局提示词'
              : '可选，留空使用内置默认提示词（仅输出单行中文标题、保留专有名词、不含引号与解释、控制在目标字数内）'
          }
          autosize={{ minRows: 2, maxRows: 5 }}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        {isOverride && (
          <div style={{ width: '100%', marginTop: 4 }}>
            <Button
              type="tertiary"
              theme="borderless"
              size="small"
              style={{ paddingLeft: 0 }}
              onClick={() => setShowAdvancedTranslateOverride(prev => !prev)}
            >
              {showAdvancedTranslateOverride
                ? '收起高级覆写（API Base / Key）'
                : '展开高级覆写（单独指定 API Base / Key，默认继承全局）'}
            </Button>
            <div style={{ display: showAdvancedTranslateOverride ? 'block' : 'none', width: '100%' }}>
              <Form.Input
                field="title_translate_api_base"
                label="覆写 API Base URL（title_translate_api_base）"
                placeholder="留空继承全局 API Base URL"
                onChange={invalidateFetchedModels}
                style={{ width: '100%' }}
                fieldStyle={{
                  alignSelf: 'stretch',
                  padding: 0,
                }}
                showClear={true}
              />
              <Form.Input
                field="title_translate_api_key"
                mode="password"
                label="覆写 API Key（title_translate_api_key）"
                placeholder="留空继承全局 API Key（已保存值脱敏显示）"
                onChange={invalidateFetchedModels}
                style={{ width: '100%' }}
                fieldStyle={{
                  alignSelf: 'stretch',
                  padding: 0,
                }}
                showClear={true}
              />
            </div>
          </div>
        )}
      </Collapse.Panel>
    </>
  )
}
export default YouTube
