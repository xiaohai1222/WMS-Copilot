package com.wmscopilot.exe.dispatch.controller;

import com.wmscopilot.exe.billing.service.BillingChargeService;
import java.util.Map;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

/**
 * 规则审单与出库交运接口控制器（wms-exe 脱敏演示代码）。
 */
@RestController
@RequestMapping("/api/v1/outbound")
public class OutboundDispatchController {

    private final BillingChargeService billingChargeService;
    private final JdbcTemplate jdbcTemplate;

    public OutboundDispatchController(
            BillingChargeService billingChargeService,
            JdbcTemplate jdbcTemplate
    ) {
        this.billingChargeService = billingChargeService;
        this.jdbcTemplate = jdbcTemplate;
    }

    @PostMapping("/dispatch")
    public Map<String, Object> dispatchOrder(@RequestBody Map<String, String> payload) {
        String orderNo = payload.getOrDefault("order_no", "");
        String tenantCode = payload.getOrDefault("tenant_code", "");
        String packagingCode = payload.getOrDefault("packaging_code", "PKG-STD-M");

        jdbcTemplate.update(
                "UPDATE warehouse_tasks SET task_status = 'DONE' WHERE order_no = ?",
                orderNo
        );
        jdbcTemplate.update(
                "UPDATE orders SET order_status = 'SHIPPING' WHERE order_no = ?",
                orderNo
        );

        int charges = billingChargeService.settleOutboundCharges(orderNo, tenantCode, packagingCode);
        return Map.of("ok", true, "order_no", orderNo, "charges_created", charges);
    }

    @GetMapping("/{orderNo}")
    public Map<String, Object> getDispatchStatus(@PathVariable String orderNo) {
        return jdbcTemplate.queryForMap(
                "SELECT order_no, order_status, warehouse_task_status, tracking_no "
                        + "FROM orders WHERE order_no = ? LIMIT 1",
                orderNo
        );
    }

    @PostMapping("/{orderNo}/reprint-label")
    public Map<String, Object> reprintShippingLabel(@PathVariable String orderNo) {
        return Map.of("ok", true, "order_no", orderNo, "label_status", "QUEUED");
    }
}
