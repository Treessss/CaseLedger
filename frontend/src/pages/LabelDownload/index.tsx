import { FilePdfOutlined } from '@ant-design/icons';
import { PageContainer } from '@ant-design/pro-components';
import { Alert, Button, Card, DatePicker, message, Space, Table, Typography } from 'antd';
import React, { useEffect, useState } from 'react';
import { ShopRequiredNotice } from '@/components';
import { ALL_SHOPS, getSelectedShopId } from '@/utils/shop';
import { getErrorMessage } from '@/utils/error';
import {
  downloadFourPxProductCategoriesPdf,
  listFourPxProductCategories,
  type FourPxProductCategory,
} from '@/services/shipping';

const LabelDownload: React.FC = () => {
  const selectedShop = getSelectedShopId();
  const shopId = selectedShop === ALL_SHOPS ? null : Number(selectedShop);
  const [date, setDate] = useState<string>();
  const [categories, setCategories] = useState<FourPxProductCategory[]>([]);
  const [totalLabels, setTotalLabels] = useState(0);
  const [loading, setLoading] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [elapsed, setElapsed] = useState(0);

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
      const response = await listFourPxProductCategories(shopId, date);
      setCategories(response.data.categories);
      setTotalLabels(response.data.total_labels);
      message.success(`共 ${response.data.total_labels} 张面单，${response.data.categories.length} 个产品分类`);
    } catch (error) {
      message.error(getErrorMessage(error, '查询 4PX 产品分类失败'), 8);
    } finally { setLoading(false); }
  };

  const download = async () => {
    if (!shopId || !date || downloading) return;
    setDownloading(true);
    message.loading({ key: 'category-pdf', content: '已开始生成面单 PDF，正在读取并合并 4PX 面单，请勿关闭页面…', duration: 0 });
    try {
      const content = await downloadFourPxProductCategoriesPdf(shopId, date);
      const url = URL.createObjectURL(content);
      const link = document.createElement('a');
      link.href = url;
      link.download = `4px-labels-${date}-by-product.pdf`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      message.destroy('category-pdf');
      message.success('已下载按产品分类的合并 PDF');
    } catch (error) {
      message.destroy('category-pdf');
      let detail = getErrorMessage(error, '下载分类面单失败，请核对日期');
      const body = (error as { response?: { data?: unknown } })?.response?.data;
      if (body instanceof Blob) {
        try { detail = (JSON.parse(await body.text()) as { message?: string }).message || detail; } catch { /* use fallback */ }
      }
      message.error(detail, 8);
    } finally { setDownloading(false); }
  };

  return <PageContainer title="4PX 面单分类下载" subTitle="按预申报日期汇总，按产品分类合并成一个 PDF">
    {!shopId ? <ShopRequiredNotice reason="面单按店铺隔离，请先选择店铺。" /> : <>
      <Card>
        <Space wrap>
          <DatePicker onChange={(_, value) => {
            setDate(typeof value === 'string' ? value : undefined);
            setCategories([]); setTotalLabels(0);
          }} />
          <Button loading={loading} disabled={!date || loading} onClick={() => void load()}>
            {loading ? `查询中 ${elapsed}s` : '查询产品分类'}
          </Button>
          <Button type="primary" icon={<FilePdfOutlined />} loading={downloading}
            disabled={!date || !categories.length || downloading} onClick={() => void download()}>
            {downloading ? `生成中 ${elapsed}s` : '下载合并 PDF'}
          </Button>
          {!!totalLabels && <Typography.Text type="secondary">共 {totalLabels} 张面单</Typography.Text>}
        </Space>
        {(loading || downloading) && <Alert showIcon type="info" style={{ marginTop: 12 }}
          message={loading
            ? `正在查询 4PX 产品分类，已等待 ${elapsed} 秒（通常需要 30–60 秒）`
            : `正在生成合并 PDF，已等待 ${elapsed} 秒；共 ${totalLabels} 张面单，请勿关闭页面。`} />}
        <Typography.Paragraph type="secondary" style={{ marginTop: 12, marginBottom: 0 }}>
          读取所选北京时间日期的全部 4PX 预申报面单。一个订单有多个商品时取数量最多的产品；每张面单只归入一个分类。
          分类名优先使用系统中配置的中文产品名；同一产品会先插入一张名称页，再放该产品的面单。
          只出 5 单及以下的分类排在最后。CF 售后补发面单不参与。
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
    </>}
  </PageContainer>;
};

export default LabelDownload;
