package demo;

import org.springframework.cloud.openfeign.FeignClient;

@FeignClient(name = "payment-service", url = "${service.payment}")
public interface PaymentClient {
    void pay();
}
