import { FilePdfOutlined } from '@ant-design/icons';
import { PageContainer } from '@ant-design/pro-components';
import { Alert, Button, Card, DatePicker, message, Progress, Space, Table, TimePicker, Typography } from 'antd';
import dayjs from 'dayjs';
import React, { useEffect, useState } from 'react';
import { ShopRequiredNotice } from '@/components';
import { ALL_SHOPS, getSelectedShopId } from '@/utils/shop';
import { getErrorMessage } from '@/utils/error';
import { getCurrentBeijingTime } from '@/utils/timezone';
import {
  getFourPxProductCategoriesJob,
  listFourPxProductCategories,
  startFourPxProductCategoriesJob,
  type FourPxProductCategory,
  type FourPxSplitVariant,
} from '@/services/shipping';

const LabelDownload: React.FC = () => {
  const selectedShop = getSelectedShopId();
  const shopId = selectedShop === ALL_SHOPS ? null : Number(selectedShop);
  const [date, setDate] = useState<string | undefined>(() => getCurrentBeijingTime('YYYY-MM-DD'));
  const [startTime, setStartTime] = useState('07:00');
  const [categories, setCategories] = useState<FourPxProductCategory[]>([]);
  const [splitVariants, setSplitVariants] = useState<FourPxSplitVariant[]>([]);
  const [downloadingVariant, setDownloadingVariant] = useState<string | null>(null);
  const [totalLabels, setTotalLabels] = useState(0);
  const [loading, setLoading] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [downloadingAll, setDownloadingAll] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [jobPhase, setJobPhase] = useState('');
  const [jobProgress, setJobProgress] = useState(0);
  const [jobDone, setJobDone] = useState(0);
  const [jobTotal, setJobTotal] = useState(0);
  const [jobWarnings, setJobWarnings] = useState<{ order_number?: string | null; tracking: string; error: string }[]>([]);

  useEffect(() => {
    if (!loading && !downloading) return;
    setElapsed(0);
    const timer = window.setInterval(() => setElapsed((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [loading, downloading]);

  const load = async () => {
    if (!shopId || !date || loading) return;
    setLoading(true);
    try {
      const response = await listFourPxProductCategories(shopId, date, startTime);
      setCategories(response.data.categories);
      setSplitVariants(response.data.split_variants || []);
      setTotalLabels(response.data.total_labels);
      const splitCount = (response.data.split_variants || []).length;
      message.success(`共 ${response.data.total_labels} 张面单，${response.data.categories.length} 个产品分类${splitCount ? `，${splitCount} 个变体单独拆分` : ''}`);
    } catch (error) {
      message.error(getErrorMessage(error, '查询 4PX 产品分类失败'), 8);
    } finally { setLoading(false); }
  };

  const download = async (variantKey?: string, all = false) => {
    if (!shopId || !date || downloading) return;
    setDownloading(true);
    setDownloadingAll(all);
    setDownloadingVariant(variantKey || null);
    setJobPhase('正在创建生成任务');
    setJobProgress(0);
    setJobDone(0);
    setJobTotal(0);
    setJobWarnings([]);
    message.loading({ key: 'category-pdf', content: '已开始生成面单 PDF，请查看下方进度…', duration: 0 });
    try {
      const started = await startFourPxProductCategoriesJob(shopId, date, startTime, variantKey, all);
      const jobId = started.data.job_id;
      // Poll until the background generator finishes. This keeps the HTTP
      // request small and gives the operator a real progress percentage.
      while (true) {
        await new Promise((resolve) => window.setTimeout(resolve, 1500));
        const response = await getFourPxProductCategoriesJob(jobId);
        const job = response.data;
        setJobPhase(job.phase || '正在生成');
        setJobProgress(job.progress || 0);
        setJobDone(job.done || 0);
        setJobTotal(job.total || 0);
        setJobWarnings(job.warnings || []);
        if (job.status === 'failed') throw new Error(job.error || '面单生成失败');
        if (job.status === 'done') {
          // Use a native browser download instead of holding a 6MB blob in
          // Axios; this avoids the long-lived XHR/network-error path entirely.
          const link = document.createElement('a');
          link.href = job.download_url || `/api/shipping/4px/categories/jobs/${jobId}/pdf`;
          const variantLabel = splitVariants.find((item) => item.variant_key === variantKey)?.variant;
          const safeVariant = (variantLabel || variantKey || '').replace(/[\\/:*?"<>|]+/g, '-');
          link.download = all
            ? `4px-labels-${date}-all.zip`
            : variantKey && safeVariant
              ? `4px-labels-${date}-${safeVariant}.pdf`
              : `4px-labels-${date}-by-product.pdf`;
          document.body.appendChild(link);
          link.click();
          link.remove();
          break;
        }
      }
      message.destroy('category-pdf');
      message.success(all ? '已下载全部面单 PDF 压缩包' : variantKey ? '已下载该变体的单独 PDF' : '已下载按产品分类的合并 PDF');
    } catch (error) {
      message.destroy('category-pdf');
      let detail = getErrorMessage(error, '下载分类面单失败，请核对日期');
      const body = (error as { response?: { data?: unknown } })?.response?.data;
      if (body instanceof Blob) {
        try { detail = (JSON.parse(await body.text()) as { message?: string }).message || detail; } catch { /* use fallback */ }
      }
      message.error(detail, 8);
    } finally { setDownloading(false); setDownloadingAll(false); setDownloadingVariant(null); }
  };

  return <PageContainer title="4PX 面单分类下载" subTitle="按预申报日期汇总，按产品分类合并成一个 PDF">
    {!shopId ? <ShopRequiredNotice reason="面单按店铺隔离，请先选择店铺。" /> : <>
      <Card>
        <Space wrap>
          <DatePicker value={date ? dayjs(date) : null} allowClear={false}
            onChange={(_, value) => {
              setDate(typeof value === 'string' ? value : undefined);
              setCategories([]); setSplitVariants([]); setTotalLabels(0);
            }} />
          <Typography.Text type="secondary">开始时间</Typography.Text>
          <TimePicker value={dayjs(`2000-01-01T${startTime}:00`)} format="HH:mm" minuteStep={1}
            allowClear={false}
            onChange={(value) => {
              setStartTime(value ? value.format('HH:mm') : '07:00');
              setCategories([]); setSplitVariants([]); setTotalLabels(0);
            }} />
          <Button loading={loading} disabled={!date || loading} onClick={() => void load()}>
            {loading ? `查询中 ${elapsed}s` : '查询产品分类'}
          </Button>
          <Button type="primary" icon={<FilePdfOutlined />} loading={downloading && !downloadingAll}
            disabled={!date || !categories.length || downloading} onClick={() => void download()}>
            {downloading && !downloadingAll ? `生成 ${jobProgress}% · ${elapsed}s` : '下载合并 PDF'}
          </Button>
          <Button icon={<FilePdfOutlined />} loading={downloadingAll}
            disabled={!date || !totalLabels || downloading} onClick={() => void download(undefined, true)}>
            {downloadingAll ? `打包 ${jobProgress}% · ${elapsed}s` : '批量下载全部 PDF（ZIP）'}
          </Button>
          {!!totalLabels && <Typography.Text type="secondary">共 {totalLabels} 张面单</Typography.Text>}
        </Space>
        {(loading || downloading) && <div style={{ marginTop: 12 }}>
          <Alert showIcon type="info"
            message={loading
              ? `正在查询 4PX 产品分类，已等待 ${elapsed} 秒（4PX 查询可能较慢，可能需要 1–3 分钟）`
              : `${jobPhase || '正在生成面单 PDF'} · 已等待 ${elapsed} 秒${jobTotal ? ` · 面单 ${jobDone}/${jobTotal}` : ''}`} />
          {downloading && <Progress percent={jobProgress} status="active" style={{ marginTop: 8 }} />}
          {!!jobWarnings.length && <Alert type="warning" showIcon style={{ marginTop: 8 }}
            message={`有 ${jobWarnings.length} 张面单不可用，已跳过`}
            description={jobWarnings.slice(0, 10).map((item) => `${item.order_number || '-'}：${item.error}`).join('；')} />}
        </div>}
        <Typography.Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
          读取所选北京时间日期的全部 4PX 预申报面单。一个订单有多个商品时取数量最多的产品；每张面单只归入一个分类。
          分类名优先使用系统中配置的中文产品名；同一产品会先插入一张名称页，再放该产品的面单。
          订单数 ≤5 的产品合并为“其他”，排在最后，不再单独插入产品名称页。单商品订单中，同颜色+同具体型号的变体每天超过 15 单时，自动从合并 PDF 移出并单独生成 PDF；不超过 15 单的变体仍按原逻辑放在合并 PDF。单独 PDF 的第一张名称页会显示该变体的总订单数。点击“批量下载全部 PDF（ZIP）”可一次下载合并 PDF 和所有单独 PDF 压缩包。CF 售后补发面单不参与。开始时间默认 07:00，可手动调整；查询截止当天 23:59，若为当天则截止当前时间。
        </Typography.Paragraph>
      </Card>
      {!!categories.length && <Card style={{ marginTop: 16 }}>
        <Table<FourPxProductCategory> rowKey="category" dataSource={categories} pagination={false}
          scroll={{ x: 800 }} columns={[
            { title: '产品分类', dataIndex: 'category' },
            { title: '订单数', dataIndex: 'order_count', width: 100 },
            { title: '面单数', dataIndex: 'label_count', width: 100 },
            { title: '订单号', dataIndex: 'order_numbers', render: (values: string[]) => values.join('、') },
          ]} />
      </Card>}
      {!!splitVariants.length && <Card style={{ marginTop: 16 }} title="单商品大单变体单独 PDF">
        <Typography.Paragraph type="secondary">
          以下变体的同颜色+同具体型号单商品订单每天超过 15 单，已从合并 PDF 移出，可分别单独下载打印；单独 PDF 名称页显示总订单数。
        </Typography.Paragraph>
        <Table<FourPxSplitVariant> rowKey="variant_key" dataSource={splitVariants} pagination={false}
          scroll={{ x: 800 }} columns={[
            { title: '变体（颜色+具体型号）', dataIndex: 'variant' },
            { title: '订单数', dataIndex: 'order_count', width: 100 },
            { title: '面单数', dataIndex: 'label_count', width: 100 },
            { title: '订单号', dataIndex: 'order_numbers', render: (values: string[]) => values.join('、') },
            { title: '操作', width: 160, render: (_, record) => (
              <Button type="primary" loading={downloadingVariant === record.variant_key} disabled={downloading}
                onClick={() => void download(record.variant_key)}>
                单独下载 PDF
              </Button>
            ) },
          ]} />
      </Card>}
    </>}
  </PageContainer>;
};

export default LabelDownload;
