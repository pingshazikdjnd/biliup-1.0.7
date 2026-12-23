'use client'

import React, { Suspense, useEffect, useRef, useState } from 'react'
import { Button, Form, Notification, Toast, Typography } from '@douyinfe/semi-ui'
import { IconPlusCircle } from '@douyinfe/semi-icons'
import { BiliType, fetcher, sendRequest, StudioEntity } from '@/app/lib/api-streamer'
import TemplateFields from '@/app/ui/TemplateFields'
import { registerMediaQuery, responsiveMap } from '@/app/lib/utils'
import useSWRMutation from 'swr/mutation'
import { useRouter, useSearchParams } from 'next/navigation'
import { FormApi } from '@douyinfe/semi-ui/lib/es/form'
import useSWR from 'swr'
import { useBiliUsers, useTypeTree } from '@/app/lib/use-streamers'
import { AuthGuard } from '@/app/lib/auth-guard'
import ProtectedLayout from '@/app/lib/protected-layout'

const Edit = () => {
  const { Paragraph } = Typography
  const searchParams = useSearchParams()
  const { trigger } = useSWRMutation('/v1/upload/streamers', sendRequest)
  const { data, error, isLoading, mutate } = useSWR<StudioEntity>(
    () => (searchParams.get('id') ? `/v1/upload/streamers/${searchParams.get('id')}` : null),
    fetcher
  )
  const router = useRouter()
  const { hasUsers, usersLoading, isError: usersError } = useBiliUsers()
  const shouldLoadTypeTree = hasUsers === true || Boolean(usersError)
  const { typeTree, isError: typeTreeError, isLoading: typeTreeLoading } = useTypeTree(
    shouldLoadTypeTree
  )
  const api = useRef<FormApi>()
  const hasMountedFormRef = useRef(false)
  const [labelPosition, setLabelPosition] = useState<'top' | 'left' | 'inset'>('inset')
  useEffect(() => {
    const unRegister = registerMediaQuery(responsiveMap.lg, {
      match: () => {
        setLabelPosition('left')
      },
      unmatch: () => {
        setLabelPosition('top')
      },
    })
    return () => unRegister()
  }, [])

  useEffect(() => {
    if (typeTreeError) {
      Notification.warning({
        title: '获取投稿分区失败',
        content: '可能是当前账号 Cookie 已失效，您仍可先更换有效投稿账号并保存模板。',
        duration: 5,
      })
    }
  }, [typeTreeError])

  if (error) return <div style={{ padding: 24 }}>加载模板失败：{error?.message || String(error)}</div>
  if ((!hasMountedFormRef.current || !data) && (isLoading || usersLoading || (shouldLoadTypeTree && typeTreeLoading && !typeTreeError)))
    return <div style={{ padding: 24 }}>Loading...</div>
  if (!data) return null
  hasMountedFormRef.current = true
  const parentTid = typeTree?.find((tt: BiliType) => {
    return tt.children?.some(ct => ct.id === data?.tid)
  })?.value
  let uploadStreamers = {
    ...data,
    tid: parentTid !== undefined ? [parentTid, data.tid] : (data.tid ? [data.tid] : undefined),
    sound: (data.dolby === 1 ? ['dolby'] : []).concat(data.hires === 1 ? ['hires'] : []),
    interaction: (data.up_close_danmu === 1 ? ['up_close_danmu'] : [])
      .concat(data.up_close_reply === 1 ? ['up_close_reply'] : [])
      .concat(data.up_selection_reply === 1 ? ['up_selection_reply'] : []),
    charging_pay: data.charging_pay === 1,
    no_reprint: data.no_reprint === 1,
    is_only_self: data.is_only_self === 1,
    isDtime: data.dtime ? true : false,
  }
  return (
    <>
      <div style={{ display: 'flex', flexDirection: 'row-reverse', paddingRight: 12 }}>
        <Button
          onClick={async () => {
            try {
              const values = await api.current?.validate()
              if (!values) return
              const studioEntity = {
                template_name: values?.template_name,
                user_cookie: values?.user_cookie,
                copyright: values?.copyright,
                id: values?.id,
                copyright_source: values?.copyright_source ?? '',
                tid: Array.isArray(values?.tid)
                  ? (values.tid[1] ?? values.tid[0] ?? data.tid)
                  : (values?.tid ?? data.tid),
                tid_v2: values?.tid_v2 ?? null,
                cover_path: values?.cover_path ?? '',
                title: values?.title ?? '',
                description: values?.description ?? '',
                dynamic: values?.dynamic ?? '',
                tags: values?.tags ?? [],
                // interactive: values?.interactive ?? 0,
                dolby: values?.sound?.includes('dolby') ? 1 : 0,
                hires: values?.sound?.includes('hires') ? 1 : 0,
                up_selection_reply: values?.interaction?.includes('up_selection_reply') ? 1 : 0,
                up_close_reply: values?.interaction?.includes('up_close_reply') ? 1 : 0,
                up_close_danmu: values?.interaction?.includes('up_close_danmu') ? 1 : 0,
                charging_pay: values?.charging_pay ? 1 : 0,
                no_reprint: values?.no_reprint ? 1 : 0,
                is_only_self: values?.is_only_self ? 1 : 0,
                mission_id: values?.mission_id,
                dtime: values?.isDtime ? values?.dtime : null,
                credits: values?.credits ?? null,
                uploader: values?.uploader ?? null,
                extra_fields: values?.extra_fields ?? '',
                section_id: values?.section_id ?? null,
              }
              const result = await trigger(studioEntity)
              await mutate(result)
              Toast.success('更新成功')
              router.push('/upload-manager')
            } catch (e: any) {
              // error handling
              Notification.error({
                title: '更新失败',
                content: <Paragraph style={{ maxWidth: 450 }}>{e?.message || '请检查表单填写内容'}</Paragraph>,
                // theme: 'light',
                // duration: 0,
                style: { width: 'min-content' },
              })
            }
          }}
          type="primary"
          icon={<IconPlusCircle size="large" />}
          theme="solid"
          style={{ marginTop: 12, marginRight: 4 }}
        >
          保存模板
        </Button>
      </div>
      <Form
        key={data.id}
        initValues={uploadStreamers}
        style={{ paddingLeft: 30, paddingBottom: 40 }}
        getFormApi={formApi => (api.current = formApi)}
        autoScrollToError
        component={TemplateFields}
        labelWidth="180px"
        labelPosition={labelPosition}
      />
    </>
  )
}

const EditTemplate: React.FC = () => {
  return (
    <AuthGuard>
      <ProtectedLayout>
        <Suspense>
          <Edit></Edit>
        </Suspense>
      </ProtectedLayout>
    </AuthGuard>
  )
}

export default EditTemplate
