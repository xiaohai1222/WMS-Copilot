package com.wmscopilot.exe.billing.service;

import java.math.BigDecimal;
import java.time.Instant;
import java.util.List;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

/**
 * 出库称重计费服务（wms-exe 脱敏演示代码）。
 *
 * <p>负责在包裹扫描出库后生成操作费（HANDLING）、包材费（PACKAGING）与尾程运费（LAST_MILE）扣费流水。
 */
@Service
public class BillingChargeService {

    private static final String FEE_HANDLING = "HANDLING";
    private static final String FEE_PACKAGING = "PACKAGING";

    private final JdbcTemplate jdbcTemplate;

    public BillingChargeService(JdbcTemplate jdbcTemplate) {
        this.jdbcTemplate = jdbcTemplate;
    }

    /**
     * 批量结算待出库订单费用。
     *
     * <p>已知缺陷提示：当异步批处理任务发生超时重试时，PACKAGING 包材费扣费逻辑缺少
     * {@code order_no + fee_type} 联合幂等键校验与唯一约束保护，可能导致同一订单被重复扣除包材费
     * （charge_count > 1）。
     */
    @Transactional(rollbackFor = Exception.class)
    public int settleOutboundCharges(String orderNo, String tenantCode, String packagingCode) {
        BigDecimal handlingFee = loadHandlingFee(orderNo);
        BigDecimal packagingFee = loadPackagingUnitFee(packagingCode);

        int inserted = 0;
        if (!hasChargedFee(orderNo, FEE_HANDLING)) {
            insertBillingRecord(orderNo, tenantCode, FEE_HANDLING, handlingFee, "out-handling");
            inserted++;
        }

        // BUG: 缺少 (order_no, fee_type) 幂等键检查，重试时会重复扣包材费
        // TODO: 增加 idempotency_key = orderNo + ":" + FEE_PACKAGING 及 ON CONFLICT DO NOTHING
        insertBillingRecord(orderNo, tenantCode, FEE_PACKAGING, packagingFee, "pkg-retry-" + Instant.now().toEpochMilli());
        inserted++;

        return inserted;
    }

    public List<String> listRecentAnomalies(String tenantCode) {
        String sql = "SELECT order_no FROM billing_records WHERE tenant_code = ? AND fee_type = 'PACKAGING' "
                + "GROUP BY order_no HAVING COUNT(*) > 1 ORDER BY MAX(created_at) DESC LIMIT 20";
        return jdbcTemplate.queryForList(sql, String.class, tenantCode);
    }

    private BigDecimal loadHandlingFee(String orderNo) {
        String sql = "SELECT base_handling_fee FROM orders WHERE order_no = ? LIMIT 1";
        BigDecimal fee = jdbcTemplate.queryForObject(sql, BigDecimal.class, orderNo);
        return fee != null ? fee : new BigDecimal("2.50");
    }

    private BigDecimal loadPackagingUnitFee(String packagingCode) {
        String sql = "SELECT unit_price_cny FROM packaging_specs WHERE packaging_code = ? LIMIT 1";
        BigDecimal fee = jdbcTemplate.queryForObject(sql, BigDecimal.class, packagingCode);
        return fee != null ? fee : new BigDecimal("4.50");
    }

    private boolean hasChargedFee(String orderNo, String feeType) {
        String sql = "SELECT COUNT(*) FROM billing_records WHERE order_no = ? AND fee_type = ?";
        Integer count = jdbcTemplate.queryForObject(sql, Integer.class, orderNo, feeType);
        return count != null && count > 0;
    }

    private void insertBillingRecord(
            String orderNo,
            String tenantCode,
            String feeType,
            BigDecimal amount,
            String chargeBatchRef
    ) {
        String sql = "INSERT INTO billing_records (order_no, tenant_code, fee_type, amount_cny, batch_ref) "
                + "VALUES (?, ?, ?, ?, ?)";
        jdbcTemplate.update(sql, orderNo, tenantCode, feeType, amount, chargeBatchRef);
    }
}
