import React, { useState, useMemo, useEffect, useCallback } from 'react'
import { FormFCChild } from '@douyinfe/semi-ui/lib/es/form'
import {
  IconChevronDown,
  IconChevronUp,
  IconMinusCircle,
  IconPlusCircle,
} from '@douyinfe/semi-icons'
import {
  Avatar,
  Banner,
  Button,
  Collapsible,
  Form,
  InputGroup,
  Typography,
  ArrayField,
  Notification,
  ScrollList,
  ScrollItem,
} from '@douyinfe/semi-ui'
import Link from 'next/link'
import { BiliType, StudioEntity } from '../lib/api-streamer'
import { useBiliUsers, useSeasons, useTypeTree } from '../lib/use-streamers'

const TemplateFields: React.FC<FormFCChild<StudioEntity & { isDtime: boolean }>> = ({
  formApi,
  values,
}) => {
  const {
    Section,
    Input,
    Select,
    Switch,
    CheckboxGroup,
    RadioGroup,
    Radio,
    Cascader,
    TagInput,
    TextArea,
  } = Form
  const { Text } = Typography
  const { biliUsers, hasUsers, usersLoading, isError: usersError } = useBiliUsers()
  const { typeTree, isError, isLoading } = useTypeTree(hasUsers === true || Boolean(usersError))
  const { seasons, isLoading: seasonsLoading } = useSeasons(values.user_cookie)
  const seasonOptions = useMemo(() => {
    const list = seasons
      ?.filter(s => s.section_id !== null && s.section_id !== undefined)
      .map(s => ({
        value: s.section_id,
        label: s.title,
      })) ?? []
    // 如果有已保存的 section_id 但选项列表里没有匹配项（正在加载中），
    // 添加一个临时选项保证回显
    if (values.section_id && !list.find(item => item.value === values.section_id)) {
      list.unshift({
        value: values.section_id,
        label: seasonsLoading ? '加载中...' : `合集 (ID: ${values.section_id})`,
      })
    }
    return list
  }, [seasons, values.section_id, seasonsLoading])
  const treeData = typeTree?.map((type: BiliType) => {
    return {
      ...type,
      children: type.children.map(cType => {
        return {
          label: (
            <>
              {cType.name}{' '}
              <Text type="quaternary" size="small">
                {cType.desc}
              </Text>
            </>
          ),
          value: cType.id,
        }
      }),
    }
  })
  const collapsed = (
    <>
      <CheckboxGroup
        field="sound"
        options={[
          { label: '杜比音效', value: 'dolby' },
          { label: 'Hi-Res无损音质', value: 'hires' },
        ]}
        direction="horizontal"
        label="音效设置"
      />
      <CheckboxGroup
        field="interaction"
        options={[
          { label: '关闭弹幕', value: 'up_close_danmu' },
          { label: '关闭评论', value: 'up_close_reply' },
          { label: '开启精选评论', value: 'up_selection_reply' },
        ]}
        direction="horizontal"
        label="互动设置"
      />
      <Input field="dynamic" label="粉丝动态" style={{ width: 464 }} />
      <Form.InputNumber
        field="tid_v2"
        label="新版分区 ID（tid_v2）"
        placeholder="留空不提交（可选）"
        min={0}
        max={4294967295}
        precision={0}
        style={{ width: 250 }}
        showClear
        extraText={
          <div style={{ fontSize: 14 }}>
            可选，用于兼容 B 站新版分区体系；留空时仅提交上方传统分区（tid）。
          </div>
        }
      />
      <Form.Select
        field="uploader"
        label="上传插件"
        initValue={values.uploader ?? 'biliup-rs'}
        style={{ width: 250 }}
        showClear
      >
        <Form.Select.Option value="bili_web">bili_web</Form.Select.Option>
        <Form.Select.Option value="biliup-rs">biliup-rs</Form.Select.Option>
        <Form.Select.Option value="Noop">Noop</Form.Select.Option>
      </Form.Select>
      <Select
        field="section_id"
        label="添加到合集"
        style={{ width: 250 }}
        optionList={seasonOptions}
        placeholder={!values.user_cookie ? '请先选择投稿账号' : (seasonsLoading ? '加载合集中...' : (seasonOptions.length === 0 ? '该账号暂无合集' : '选择合集'))}
        showClear
        disabled={!values.user_cookie}
        extraText={
          <div style={{ fontSize: 14 }}>
            选择后，视频上传完成会自动添加到对应合集中。
          </div>
        }
      />
      <Switch field="no_reprint" label="自制声明" />
      <Switch field="is_only_self" label="仅自己可见" />
      <Form.Switch field="charging_pay" label="开启充电面板" />
      <ArrayField field="credits">
        {({ add, arrayFields }) => (
          <Form.Section text="简介@替换">
            <div className="semi-form-field-extra" style={{ fontSize: '14px' }}>
              如需在简介中@别人，请使用此项。示例：
              <br />
              简介：{'\u007B'}streamer{'\u007D'}主播直播间地址：{'\u007B'}url{'\u007D'} 【@credit】
              <br />
              其中的&quot;@credit&quot;会依次替换为下面输入的@
            </div>
            <Button icon={<IconPlusCircle />} onClick={() => add()} theme="light">
              添加行
            </Button>
            {arrayFields.map(({ field, key, remove }, i) => (
              <div key={key} style={{ width: 1000, display: 'flex' }}>
                <InputGroup>
                  <Input field={`${field}.username`} label="需要@的用户名" placeholder="username" />
                  <Input field={`${field}.uid`} label="需要@的uid" placeholder="uid" />
                </InputGroup>
                <Button
                  type="danger"
                  theme="borderless"
                  icon={<IconMinusCircle />}
                  onClick={remove}
                  style={{ margin: 12 }}
                />
              </div>
            ))}
          </Form.Section>
        )}
      </ArrayField>
    </>
  )
  const [isOpen, setOpen] = useState(false)
  const list = biliUsers?.map(item => {
    return {
      value: item.value,
      label: (
        <>
          <Avatar size="extra-small" src={item.face} />
          <span style={{ marginLeft: 8 }}>{item.name}</span>
        </>
      ),
    }
  })
  const toggle = () => {
    setOpen(!isOpen)
    formApi.scrollToField('isDtime')
  }
  const scrollStyle = {
    border: 'unset',
    boxShadow: 'unset',
    width: 300,
    height: 300,
  }
  const allowedHoursList = new Array(24 * 15).fill(0).map((_, i) => {
    return {
      value: i,
      text: `${i}小时`,
      disabled: i < 4 || i >= 24 * 15,
    }
  })
  const allowedMinutesList = new Array(60 / 5).fill(0).map((_, i) => {
    return {
      value: i * 5,
      text: `${i * 5}分钟`,
    }
  })
  const [selectedHours, setSelectedHours] = useState(4)
  const [selectedMinutes, setSelectedMinutes] = useState(0)

  useEffect(() => {
    const dtime = formApi.getValue('dtime')
    if (dtime) {
      const hours = Math.floor(dtime / 3600)
      const minutes = Math.floor((dtime % 3600) / 60)
      if (hours >= 4 && hours < 24 * 15) {
        setSelectedHours(hours)
        setSelectedMinutes(Math.floor(minutes / 5) * 5)
      }
    }
  }, [formApi])

  return (
    <>
      <Section text={'基本信息'}>
        {!usersLoading && Boolean(usersError) && (
          <Banner
            type="danger"
            fullMode={false}
            bordered
            closeIcon={null}
            style={{ marginBottom: 16, maxWidth: 560 }}
            description="加载投稿账号列表失败，请检查后端服务状态或刷新重试。"
          />
        )}
        {!usersLoading && hasUsers === false && (
          <Banner
            type="warning"
            fullMode={false}
            bordered
            closeIcon={null}
            style={{ marginBottom: 16, maxWidth: 560 }}
            description={
              <span>
                尚未绑定 B 站投稿账号，无法获取账号列表与投稿分区。请先前往{' '}
                <Link href="/upload-manager" style={{ color: 'var(--semi-color-link)' }}>
                  投稿管理
                </Link>{' '}
                页面右上角点击用户图标绑定账号。
              </span>
            }
          />
        )}
        <Input
          rules={[{ required: true }]}
          field="template_name"
          label="模板名称"
          style={{ width: 464 }}
        />
        <Form.Select
          rules={[{ required: true }]}
          field="user_cookie"
          label={{ text: '投稿账号' }}
          style={{ width: 220 }}
          optionList={list}
          placeholder={
            !usersLoading && Boolean(usersError)
              ? '加载账号列表失败，请刷新重试'
              : !usersLoading && hasUsers === false
                ? '暂无可用投稿账号，请先绑定'
                : '请选择投稿账号'
          }
          onChange={() => {
            formApi.setValue('section_id', undefined)
          }}
        />
      </Section>
      <Section text={'基本设置'}>
        <Input
          field="title"
          label="视频标题"
          style={{ width: 464 }}
          placeholder="稿件标题"
          extraText={
            <div style={{ fontSize: 14 }}>
              {'\u007B'}streamer{'\u007D'}: 录播备注
              <br />
              {'\u007B'}title{'\u007D'}: 直播标题
              <br />
              %Y-%m-%d %H_%M_%S: 开始录制时的 年-月-日 时_分_秒
            </div>
          }
        />
        <RadioGroup
          field="copyright"
          label="类型"
          direction="vertical"
          initValue={formApi.getValue('copyright') ?? 2}
          extraText={<div style={{ fontSize: 14 }}>如不填写转载来源默认为直播间地址</div>}
        >
          <Radio value={2} style={{ alignItems: 'center', flexShrink: 0 }}>
            <span style={{ flexShrink: 0 }}>转载</span>
            <Input
              field="copyright_source"
              onClick={() => formApi.setValue('copyright', 2)}
              placeholder="转载视频请注明来源（例：转自http://www.xx.com/yy）注明来源会更快地通过审核哦"
              noLabel
              fieldStyle={{ padding: 0, marginLeft: 24, width: 560 }}
            />
          </Radio>
          <div onClick={() => formApi.setValue('copyright_source', '')}>
            <Radio value={1}>自制</Radio>
          </div>
        </RadioGroup>
        <Cascader
          field="tid"
          label="分区"
          style={{ width: 272 }}
          treeData={treeData}
          placeholder={
            !usersLoading && hasUsers === false
              ? '绑定账号后可加载分区'
              : isLoading
                ? '正在加载分区...'
                : isError
                  ? usersError
                    ? '账号列表加载失败，获取分区失败'
                    : '获取分区失败，请检查账号 Cookie'
                  : '投稿分区'
          }
          dropdownStyle={{ maxWidth: 670 }}
          rules={[{ required: true }]}
        />
        <TagInput
          max={12}
          maxLength={20}
          field="tags"
          label="标签"
          allowDuplicates={false}
          addOnBlur={true}
          separator=","
          placeholder="可用英文逗号分隔以批量输入标签，失焦/Enter 以保存"
          onChange={v => console.log(v)}
          style={{ width: 560 }}
          rules={[{ required: true, message: 'Tag不能为空' }]}
          onExceed={v => {
            Notification.warning({
              title: '标签输入错误',
              position: 'top',
              content: '标签数量不能超过12个',
              duration: 3,
            })
          }}
          onInputExceed={v => {
            Notification.warning({
              title: '标签输入错误',
              position: 'top',
              content: '单个标签字数不能超过20',
              duration: 3,
            })
          }}
        />
        <Input
          field="cover_path"
          label="视频封面"
          style={{ width: 464 }}
          placeholder="/cover/up.jpg"
        />
        <TextArea
          style={{ maxWidth: 560 }}
          field="description"
          label="简介"
          placeholder="填写更全面的相关信息，让更多的人能找到你的视频吧"
          autosize
          maxCount={2000}
          showClear
        />
        <TextArea
          style={{ maxWidth: 560 }}
          field="extra_fields"
          label="额外字段"
          placeholder="Json格式，示例：{key: 'value'}"
          autosize
          maxCount={2000}
          showClear
          rules={[
            {
              validator: (rule, value) => {
                if (!value) return true;
                try {
                  const parsed = JSON.parse(value);
                  return parsed !== null && typeof parsed === 'object' && !Array.isArray(parsed);
                } catch (e) {
                  return false;
                }
              },
              message: '请输入正确的Json对象格式文本',
            }
          ]}
        />

        <div style={{ display: 'flex', alignItems: 'center', color: 'var(--semi-color-tertiary)' }}>
          <Switch
            field="isDtime"
            label={{ text: '定时发布' }}
            checkedText="｜"
            uncheckedText="〇"
            onChange={checked => {
              if (checked && !formApi.getValue('dtime')) {
                formApi.setValue('dtime', selectedHours * 3600 + selectedMinutes * 60)
              }
            }}
          />
          <span style={{ paddingLeft: 12, fontSize: 12 }}>
            (当前+2小时 ≤ 可选时间 ≤
            当前+15天，转载稿件撞车判定以过审发布时间为准。上传速度不佳的机器请谨慎开启，或设置更大的延迟时间。)
          </span>
        </div>
        {values.isDtime ? (
          <ScrollList
            style={scrollStyle}
            header={'延迟时间'}
            footer={
              <Button
                size="small"
                type="primary"
                onClick={() => {
                  const delaySeconds = selectedHours * 3600 + selectedMinutes * 60
                  formApi.setValue('dtime', delaySeconds)
                  Notification.success({
                    title: '保存成功',
                    content: `延迟时间：${selectedHours}小时${selectedMinutes}分钟`,
                    duration: 3,
                    position: 'top',
                  })
                  console.log(delaySeconds)
                }}
              >
                确认
              </Button>
            }
          >
            <ScrollItem
              mode="wheel"
              cycled={true}
              list={allowedHoursList}
              type={1}
              selectedIndex={allowedHoursList.findIndex(item => item.value === selectedHours)}
              onSelect={item => {
                const nextHours = Number(item.value)
                setSelectedHours(nextHours)
                formApi.setValue('dtime', nextHours * 3600 + selectedMinutes * 60)
              }}
            />
            <ScrollItem
              mode="wheel"
              cycled={true}
              list={allowedMinutesList}
              type={2}
              selectedIndex={allowedMinutesList.findIndex(item => item.value === selectedMinutes)}
              onSelect={item => {
                const nextMinutes = Number(item.value)
                setSelectedMinutes(nextMinutes)
                formApi.setValue('dtime', selectedHours * 3600 + nextMinutes * 60)
              }}
            />
          </ScrollList>
        ) : null}
      </Section>

      <Section
        style={{ paddingBottom: 40 }}
        text={
          <div style={{ cursor: 'pointer' }} onClick={toggle}>
            更多设置{' '}
            {isOpen ? (
              <IconChevronUp style={{ marginLeft: 12 }} />
            ) : (
              <IconChevronDown style={{ marginLeft: 12 }} />
            )}
          </div>
        }
      >
        <Collapsible isOpen={isOpen} keepDOM>
          {collapsed}
        </Collapsible>
      </Section>
    </>
  )
}

export default TemplateFields
