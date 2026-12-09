'use client'
import React, { useEffect, useRef, useState } from 'react'
import { Banner, Button, Collapse, Form, Modal, Notification, Space, Tag, useFormApi } from '@douyinfe/semi-ui'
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
  const statusSeqRef = useRef(0)

  useEffect(() => {
    if (initValues) {
      Object.entries(initValues).forEach(([key, value]) => {
        formApi.setValue(key, value)
      })
    }
  }, [initValues, formApi])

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
      </Collapse.Panel>
    </>
  )
}
export default YouTube
