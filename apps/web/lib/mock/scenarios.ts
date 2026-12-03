import type { Scenario } from "@/lib/types";

export const SCENARIOS: Scenario[] = [
  {
    id: "sku-unmapped",
    orderLabel: "CB202611200001",
    title: "SKU 未映射卡审",
    summary: "TikTok 新店铺 SKU 卡在待审核",
    prompt: "请排查订单 CB202611200001 为什么卡在待审核。",
  },
  {
    id: "billing-adjust",
    orderLabel: "CB202611200002",
    title: "包材重复扣费",
    summary: "包材费多扣，MES 贴标费漏扣",
    prompt: "请核对订单 CB202611200002 的账单，包材费和 MES 加工费是否有异常。",
  },
  {
    id: "logistics-claim",
    orderLabel: "CB202611150003",
    title: "云途超期未上网",
    summary: "连续 8 天无扫描，判断赔付",
    prompt:
      "订单 CB202611150003 的云途运单长时间没有上网，请判断是否触发赔付并给出工单提案。",
  },
  {
    id: "inventory-repair",
    orderLabel: "SKU-WH-9001",
    title: "仓位快照截断",
    summary: "SZ-A01 进销存快照少算",
    prompt: "请诊断仓库 SZ-A01 中 SKU-WH-9001 的仓位快照偏差，租户是 TNT-NOVA。",
  },
  {
    id: "archive-lookup",
    orderLabel: "CB202603100088",
    title: "半年归档回查",
    summary: "热表查无此单，下钻归档库",
    prompt: "热表查不到订单 CB202603100088，请帮我确认它在哪里。",
  },
  {
    id: "healthy-control",
    orderLabel: "CB202611280006",
    title: "正常单对照组",
    summary: "已妥投，核对后不应建单",
    prompt: "请全面核查订单 CB202611280006 是否存在异常，不要误报。",
  },
];

const ORDER_TO_SCENARIO: Record<string, string> = {
  CB202611200001: "sku-unmapped",
  CB202611200002: "billing-adjust",
  CB202611150003: "logistics-claim",
  CB202603100088: "archive-lookup",
  CB202611280006: "healthy-control",
};

export function resolveScenarioId(message: string, explicit?: string): string | null {
  if (explicit && SCENARIOS.some((item) => item.id === explicit)) return explicit;
  if (message.includes("SKU-WH-9001")) return "inventory-repair";
  for (const [orderNo, scenarioId] of Object.entries(ORDER_TO_SCENARIO)) {
    if (message.includes(orderNo)) return scenarioId;
  }
  return null;
}
