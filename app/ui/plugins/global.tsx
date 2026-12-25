'use client'
import React, { useState } from 'react'
import styles from '../../styles/dashboard.module.scss'
import {
  Button,
  Form,
  Notification,
  Select,
  Space,
  Toast,
  Typography,
  useFormApi,
  useFormState,
} from '@douyinfe/semi-ui'
import { IconUpload, IconDownload, IconMail } from '@douyinfe/semi-icons'
import { sendRequest } from '../../lib/api-streamer'

const SMTP_REQUIRED_FIELDS = [
  'notify_smtp_host',
  'notify_smtp_user',
  'notify_smtp_pass',
  'notify_email_to',
] as const

const hasValidRecipients = (value: unknown): boolean => {
  if (typeof value !== 'string') return false
  return value
    .split(/[,;]/)
    .map(item => item.trim())
    .some(Boolean)
}

const Global: React.FC = () => {
  const formState = useFormState()
  const formApi = useFormApi()
  const [testingEmail, setTestingEmail] = useState(false)
  const isSyncDownloader = formState.values?.downloader === 'sync-downloader'

  const validateSmtpRequired = (label: string, isRecipientList = false) => (val: unknown) => {
    if (!formApi.getValue('notify_email_enabled')) {
      return ''
    }
    if (isRecipientList) {
      return hasValidRecipients(val) ? '' : `开启邮件告警时必须填写${label}`
    }
    if (typeof val !== 'string' || !val.trim()) {
      return `开启邮件告警时必须填写${label}`
    }
    return ''
  }

  const handleTestEmail = async () => {
    const values = formApi.getValues() || {}
    const payload = {
      notify_smtp_host: values.notify_smtp_host,
      notify_smtp_port: values.notify_smtp_port,
      notify_smtp_user: values.notify_smtp_user,
      notify_smtp_pass: values.notify_smtp_pass,
      notify_email_to: values.notify_email_to,
    }
    SMTP_REQUIRED_FIELDS.forEach(field => formApi.setError(field, ''))
    const missing: string[] = []
    if (typeof payload.notify_smtp_host !== 'string' || !payload.notify_smtp_host.trim()) {
      formApi.setError('notify_smtp_host', '请填写 SMTP 服务器地址（例如 smtp.qq.com）')
      missing.push('SMTP 服务器地址')
    }
    if (typeof payload.notify_smtp_user !== 'string' || !payload.notify_smtp_user.trim()) {
      formApi.setError('notify_smtp_user', '请填写 SMTP 用户名/发件人邮箱')
      missing.push('发件人邮箱')
    }
    if (typeof payload.notify_smtp_pass !== 'string' || !payload.notify_smtp_pass.trim()) {
      formApi.setError('notify_smtp_pass', '请填写 SMTP 密码/授权码')
      missing.push('SMTP 授权码')
    }
    if (!hasValidRecipients(payload.notify_email_to)) {
      formApi.setError('notify_email_to', '请填写收件人邮箱')
      missing.push('收件人邮箱')
    }
    if (missing.length > 0) {
      Toast.warning(`请先填写完整配置：${missing.join('、')}`)
      return
    }

    setTestingEmail(true)
    try {
      const res = await sendRequest('/v1/notify/test', { arg: payload })
      Toast.success(res?.message || '测试邮件发送成功，请检查收件箱')
    } catch (e: any) {
      Notification.error({
        title: '测试邮件发送失败',
        content: (
          <Typography style={{ maxWidth: 450 }}>
            {e?.message || String(e)}
          </Typography>
        ),
        style: { width: 'min-content' },
      })
    } finally {
      setTestingEmail(false)
    }
  }

  return (
    <>
      {/* 全局下载 */}
      <div className={styles.frameDownload}>
        <div className={styles.frameInside}>
          <div className={styles.group}>
            <div className={styles.buttonOnlyIconSecond} />
            <div
              className={styles.lineStory}
              style={{
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
              }}
            >
              <IconDownload size="small" />
            </div>
          </div>
          <p className={styles.meegoSharedWebWorkIt}>全局下载设置</p>
        </div>
        <Form.Select
          label="下载插件（downloader）"
          field="downloader"
          placeholder="stream-gears（默认）"
          // initValue="stream-gears"
          extraText={
            <div style={{ fontSize: '14px' }}>
              选择全局默认的下载插件, 可选:
              <br />
              1. streamlink（仅限 hls 流，不支持的流将回退到 ffmpeg。非 Docker 用户需自行安装 FFmpeg）
              <br />
              2. ffmpeg（非 Docker 用户需自行安装 FFmpeg）
              <br />
              3. stream-gears（默认。防 FLV 流花屏）
              <br />
              4. sync-downloader（流式边录边传，需先为主播设定上传模板。不受
              pool2/threads/segment_time 控制，默认 3 线程上传，请确保上传带宽充足。非 Docker 用户需自行安装 FFmpeg）详见 Wiki <a href="https://github.com/biliup/biliup/wiki/%E8%BE%B9%E5%BD%95%E8%BE%B9%E4%BC%A0%E5%8A%9F%E8%83%BD" target="_blank" rel="noopener noreferrer" >点击查看</a>
              <br />
              5. ytarchive（仅适用于 Youtube Live）
              <br />
              6. mesio（FLV/HLS 实时时间戳修复，需自行安装 mesio）详见 <a href="https://github.com/hua0512/rust-srec/releases" target="_blank" rel="noopener noreferrer" >Releases 下载</a>
            </div>
          }
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        >
          <Select.Option value="streamlink">streamlink（hls多线程下载）</Select.Option>
          <Select.Option value="ffmpeg">ffmpeg</Select.Option>
          <Select.Option value="stream-gears">stream-gears（默认）</Select.Option>
          <Select.Option value="sync-downloader">sync-downloader（边录边传）</Select.Option>
          <Select.Option value="ytarchive">ytarchive（仅适用于 Youtube Live）</Select.Option>
          <Select.Option value="mesio">mesio（FLV/HLS 实时时间戳修复，需自行安装 mesio）</Select.Option>
        </Form.Select>
        <div style={{ display: isSyncDownloader ? 'block' : 'none', width: '100%' }}>
          <Form.Input
            field="sync_save_dir"
            label="边录边传额外保存本地目录（sync_save_dir）"
            placeholder=""
            style={{ width: '100%' }}
            fieldStyle={{
              alignSelf: 'stretch',
              padding: 0,
            }}
            showClear={true}
            disabled={!isSyncDownloader}
            rules={
              isSyncDownloader
                ? [
                    {
                      pattern: /^[^*|?"<>]*$/,
                      message: '路径中不能包含Windows不允许的字符 * | ? " < >',
                    },
                    {
                      pattern: /^(?![a-zA-Z]：).*$/,
                      message: '以字母开头时，第二个字符不能是中文冒号',
                    },
                    {
                      pattern: /^[^:]*$|^[a-zA-Z]:[\/\\][^:]*$/,
                      message: '冒号只能出现在第二个字符位置，且后面必须连接斜杠',
                    },
                    {
                      pattern: /^(?!.*?\.{3,})(?!.*?\.{2}(?![\/\\])).*$/,
                      message: '点号最多只能连续出现两次，且后面必须连接斜杠',
                    },
                    {
                      pattern: /^(?!.*\/\\)(?!.*\\\/).*$/,
                      message: '不允许连接正反斜杠',
                    },
                    {
                      pattern: /^(?!.*([\\]{3,}|[\/]{2,})).*$/,
                      message: '反斜杠最多只能连续出现两次，正斜杠最多只能连续出现一次',
                    },
                  ]
                : []
            }
            stopValidateWithError={true}
          />
        </div>
        <Form.Input
          field="mesio_path"
          label="mesio 可执行文件路径（mesio_path）"
          placeholder="留空默认从系统 PATH 查找 mesio"
          extraText={
            <div style={{ fontSize: '14px' }}>
              可选。留空则从系统 PATH 查找 mesio；即使全局使用其他下载器、仅单主播覆写 mesio 时也生效。
            </div>
          }
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          label="视频分段大小（file_size）"
          extraText={
            <div style={{ fontSize: '14px' }}>
              录像单文件大小限制，超过此大小触发文件分割。下载回放时无法使用。
              <br />
              单位：Byte，示例：4294967296（4GB）
            </div>
          }
          field="file_size"
          placeholder=""
          suffix={'Byte'}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="segment_time"
          extraText={
            <div style={{ fontSize: '14px' }}>
              录像单文件时间限制，超过此时长触发文件分割。
              <br />
              格式：&apos;00:00:00&apos;（时:分:秒）
            </div>
          }
          label="视频分段时长（segment_time）"
          placeholder="01:00:00"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
          rules={[
            {
              pattern: /^[^：]*$/,
              message: '请使用英文冒号',
            },
            {
              pattern: /^[0-9:]*$/,
              message: '只接受数字和英文冒号',
            },
            {
              pattern: /^[0-9]{2,4}:[0-5][0-9]:[0-5][0-9]$/,
              message: '分或秒不符合规范',
            },
          ]}
          stopValidateWithError={true}
        />
        <Form.Input
          field="filename_prefix"
          extraText={
            <div style={{ fontSize: '14px' }}>
              全局文件名模板。可被单个主播文件名模板覆盖。可用变量如下
              <br />
              {'\u007B'}streamer{'\u007D'}: 录播备注（必须保留）
              <span style={{ margin: '0 20px' }}></span>
              {'\u007B'}title{'\u007D'}: 直播标题
              <br />
              %Y-%m-%d %H_%M_%S: 开始录制时的 年-月-日 时_分_秒
            </div>
          }
          label="文件名模板（filename_prefix）"
          placeholder="{streamer}%Y-%m-%dT%H_%M_%S"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.Switch
          field="segment_processor_parallel"
          extraText={<div style={{ fontSize: '14px' }}>开启后无法保证分段后处理先后执行顺序</div>}
          label="视频分段后处理并行（segment_processor_parallel)"
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.InputNumber
          field="filtering_threshold"
          extraText={
            <div style={{ fontSize: '14px' }}>
              小于此大小的视频文件将会被过滤删除。
              <br />
              单位：MB
            </div>
          }
          label="碎片过滤（filtering_threshold）"
          suffix={'MB'}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="stream_read_timeout"
          label="拉流读取超时（stream_read_timeout）"
          extraText={
            <div style={{ fontSize: '14px' }}>
              单次网络读取超时时间，留空保持默认（ffmpeg / streamlink 默认 20 秒，mesio 默认 30 秒）。
              <br />
              单位：秒
            </div>
          }
          placeholder="默认 20 (ffmpeg) / 30 (mesio)"
          suffix="s"
          min={1}
          precision={0}
          step={5}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="stream_stall_timeout"
          label="假死流看门狗超时（stream_stall_timeout）"
          extraText={
            <div style={{ fontSize: '14px' }}>
              监测文件体积与分段输出的看门狗阈值，连续超过该时长无进展则主动终止并触发重连。默认 60 秒；设为 0 关闭。
              <br />
              单位：秒
            </div>
          }
          placeholder="60"
          suffix="s"
          min={0}
          step={5}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />

        <Form.InputNumber
          field="delay"
          label="下播延迟检测（delay)"
          extraText={
            <div style={{ fontSize: '14px' }}>
              当检测到主播下播后，延迟一定时间再次检测确认，避免特殊情况提早启动上传导致分稿件。
              <br />
              单位：秒
              <br />
              默认延迟时间为 0 秒
            </div>
          }
          placeholder="0"
          suffix="s"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="event_loop_interval"
          extraText={
            <div style={{ fontSize: '14px' }}>
              单个主播检测间隔时间，单位：秒。比如虎牙有10个主播，每个主播会间隔10秒检测
              <br />
              单位：秒
            </div>
          }
          label="直播事件检测间隔（event_loop_interval）"
          suffix="s"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="pool1_size"
          extraText="负责下载事件的线程池大小，用于限制最大同时录制数。"
          label="下载线程池大小（pool1_size）"
          placeholder={5}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="disk_upload_threshold_gb"
          label="磁盘触发上传软水位阈值（disk_upload_threshold_gb）"
          extraText={
            <div style={{ fontSize: '14px' }}>
              每段录制完成后检测磁盘剩余空间，若低于该阈值则主动提前结束本轮录制并触发上传清理以腾出空间。0 为不开启。
              <br />
              单位：GB（支持小数）
            </div>
          }
          placeholder="0"
          suffix="GB"
          min={0}
          step={0.1}
          precision={2}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="disk_stop_threshold_gb"
          label="磁盘停止录制硬水位阈值（disk_stop_threshold_gb）"
          extraText={
            <div style={{ fontSize: '14px' }}>
              新开录制前检测磁盘剩余空间，若低于该阈值则暂停新开录制以保护系统文件、数据库和 Cookie。0 为不开启。
              <br />
              单位：GB（支持小数）
            </div>
          }
          placeholder="0"
          suffix="GB"
          min={0}
          step={0.1}
          precision={2}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
      </div>

      <Space />

      {/* 全局上传 */}
      <div className={styles.frameUpload}>
        <div className={styles.frameInside}>
          <div className={styles.group}>
            <div className={styles.buttonOnlyIconSecond} />
            <div
              className={styles.lineStory}
              style={{
                color: 'var(--semi-color-bg-0)',
                display: 'flex',
              }}
            >
              <IconUpload size="small" />
            </div>
          </div>
          <p className={styles.meegoSharedWebWorkIt}>全局上传设置</p>
        </div>

        <Form.Select
          field="submit_api"
          label="提交接口（submit_api）"
          extraText="B站投稿提交接口，默认走 web（网页端）。biliup-rs 支持 web（默认）/ app / b-cut-android；bili_web 仅支持 web；sync-downloader（边录边传）支持 web / client。"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        >
          <Form.Select.Option value="web">网页（web，推荐/默认）</Form.Select.Option>
          <Form.Select.Option value="app">安卓APP（app）</Form.Select.Option>
          <Form.Select.Option value="b-cut-android">BCut安卓APP（b-cut-android）</Form.Select.Option>
          {isSyncDownloader && (
            <Form.Select.Option value="client">客户端（client，仅边录边传）</Form.Select.Option>
          )}
        </Form.Select>
        <Form.Select
          field="lines"
          label="上传线路（lines）"
          extraText="b站上传线路选择，默认为自动模式，可手动切换为 bldsa/cnbldsa/andsa/atdsa、bda2/cnbd/anbd/atbd、tx/cntx/antx/attx、txa、alia、estx、akbd、qn 等线路"
          placeholder="AUTO（自动，默认）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        >
          <Form.Select.Option value="AUTO">AUTO（自动，默认）</Form.Select.Option>
          <Form.Select.Option value="bldsa">bldsa（大陆-B站自建DSA）</Form.Select.Option>
          <Form.Select.Option value="cnbldsa">cnbldsa（大陆-B站自建DSA .cn）</Form.Select.Option>
          <Form.Select.Option value="andsa">andsa（大陆-B站自建DSA anitama.cn）</Form.Select.Option>
          <Form.Select.Option value="atdsa">atdsa（大陆-B站自建DSA anitama.net）</Form.Select.Option>
          <Form.Select.Option value="bda2">bda2（大陆-百度云）</Form.Select.Option>
          <Form.Select.Option value="cnbd">cnbd（大陆-百度云 .cn）</Form.Select.Option>
          <Form.Select.Option value="anbd">anbd（大陆-百度云 anitama.cn）</Form.Select.Option>
          <Form.Select.Option value="atbd">atbd（大陆-百度云 anitama.net）</Form.Select.Option>
          <Form.Select.Option value="tx">tx（大陆-腾讯云EO）</Form.Select.Option>
          <Form.Select.Option value="cntx">cntx（大陆-腾讯云EO .cn）</Form.Select.Option>
          <Form.Select.Option value="antx">antx（大陆-腾讯云EO anitama.cn）</Form.Select.Option>
          <Form.Select.Option value="attx">attx（大陆-腾讯云EO anitama.net）</Form.Select.Option>
          <Form.Select.Option value="txa">txa（海外-腾讯云EO）</Form.Select.Option>
          <Form.Select.Option value="alia">alia（海外-阿里云）</Form.Select.Option>
          <Form.Select.Option value="estx">estx（B站自建 esheep）</Form.Select.Option>
          <Form.Select.Option value="akbd">akbd（B站自建 aikobo）</Form.Select.Option>
          <Form.Select.Option value="qn">qn（全球-七牛）</Form.Select.Option>
        </Form.Select>
        <Form.InputNumber
          field="threads"
          placeholder={3}
          extraText="单文件并发上传数,未达到带宽上限时,增大此值可提高上传速度(不要设置过大,部分线路限制为8,如速度不佳优先调整上传线路)"
          label="上传并发（threads）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="max_upload_limit"
          placeholder={8}
          extraText="录播上传次数上限，防止因意外情况如B站接口抽风、录播本身损坏导致录播反复上传浪费宽带或被B站风控（注：限制是记录在程序上下文中的，重启程序会重置上传次数限制；且为了保证尽量不改动老用户使用逻辑，默认将此值设置为一个较大的值，一般推荐设置为2-3）"
          label="上传重试次数限制（max_upload_limit）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />

        <Form.Switch
          field="auto_repair_flv"
          extraText={
            <div style={{ fontSize: '14px' }}>
              默认关闭。开启后，当投稿提交被 B 站打回 21588（时间戳跳变）且能精确定位到损坏分P时，自动调用 mesio --fix 无损修复该分P并重传一次；若磁盘剩余空间不足以修复（含硬水位余量），将直接删除该损坏分P并重传其余完好分P（若无 mesio 或修复失败则保留原文件并停止重试）。
            </div>
          }
          label="21588 时间戳跳变自动修复（auto_repair_flv）"
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />

        <Form.InputNumber
          field="pool2_size"
          extraText={
            <div style={{ fontSize: '14px' }}>负责上传事件的线程池大小。根据实际带宽设置。</div>
          }
          placeholder={3}
          label="上传线程池大小（pool2_size）"
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Switch
          field="use_live_cover"
          extraText={
            <div style={{ fontSize: '14px' }}>
              使用直播间封面作为投稿封面。此封面优先级低于单个主播指定的自定义封面，保存于cover文件夹下，上传后自动删除。
              <br />
              目前支持平台：哔哩哔哩，克拉克拉，Twitch，YouTube。
            </div>
          }
          label="使用直播间封面作为投稿封面（use_live_cover)"
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Switch
          field="notify_email_enabled"
          extraText={
            <div style={{ fontSize: '14px' }}>
              在不可自愈上传失败、达到重试上限或触发磁盘硬水位时异步发送邮件告警。开启后需完整填写下方 SMTP 服务器、发件人、授权码与收件人（灰色占位符不是默认值）。
            </div>
          }
          label="启用邮件告警通知（notify_email_enabled）"
          onChange={checked => {
            if (!checked) {
              SMTP_REQUIRED_FIELDS.forEach(field => formApi.setError(field, ''))
            }
          }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
        />
        <Form.Input
          field="notify_smtp_host"
          label="SMTP 服务器地址（notify_smtp_host）"
          placeholder="必填，例如：smtp.qq.com"
          extraText={
            <div style={{ fontSize: '14px' }}>
              请手动输入（占位提示不会自动作为默认值）。例如 QQ 邮箱填 smtp.qq.com，163 邮箱填 smtp.163.com。
            </div>
          }
          validate={validateSmtpRequired('SMTP 服务器地址（例如 smtp.qq.com）')}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.InputNumber
          field="notify_smtp_port"
          label="SMTP 端口（notify_smtp_port）"
          placeholder="留空默认 465"
          min={1}
          max={65535}
          extraText={
            <div style={{ fontSize: '14px' }}>
              QQ 邮箱 SSL 请使用 465 端口；STARTTLS 请使用 587 端口。留空默认 465。
            </div>
          }
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.Input
          field="notify_smtp_user"
          label="SMTP 用户名/发件人邮箱（notify_smtp_user）"
          placeholder="必填，例如：example@qq.com"
          validate={validateSmtpRequired('SMTP 用户名/发件人邮箱')}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.Input
          field="notify_smtp_pass"
          mode="password"
          label="SMTP 密码/授权码（notify_smtp_pass）"
          placeholder="必填，请输入邮箱 SMTP 授权码（非登录密码）"
          validate={validateSmtpRequired('SMTP 密码/授权码')}
          style={{ width: '100%' }}
          fieldStyle={{
            alignSelf: 'stretch',
            padding: 0,
          }}
          showClear={true}
        />
        <Form.Input
          field="notify_email_to"
          label="收件人邮箱（notify_email_to）"
          placeholder="必填，多个收件人用逗号分隔，例如：a@qq.com, b@qq.com"
          validate={validateSmtpRequired('收件人邮箱', true)}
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
            gap: 12,
            flexWrap: 'wrap',
            alignSelf: 'stretch',
            marginTop: 4,
          }}
        >
          <Button
            type="secondary"
            icon={<IconMail />}
            loading={testingEmail}
            onClick={handleTestEmail}
          >
            发送测试邮件
          </Button>
          <Typography.Text type="tertiary" style={{ fontSize: 13 }}>
            直接使用上方当前表单中的 SMTP 配置发信验证（无需先保存，不受冷却限制）。
          </Typography.Text>
        </div>
      </div>
    </>
  )
}

export default Global
