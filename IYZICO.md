# Expert app checkout

## Staging setup

1. Use an isolated copy of the portal database. Check that the student ID and product ID are numeric and that orders accepts JSON items. Apply [the migration](supabase/migrations/20261218000002_checkout.sql) once. Use the service role only on the server. Verify the profile columns for address (address or adres), city, name, phone and email. Saving a delivery address replaces the private delivery record only.
2. Use a strong Flask SECRET_KEY. Configure the following server environment variables using the secret store. Keep keys out of the Expo project and version control.

       IYZICO_MODE=sandbox
       IYZICO_SANDBOX_API_KEY=<sandbox key>
       IYZICO_SANDBOX_SECRET_KEY=<sandbox secret>
       IYZICO_CALLBACK_BASE=https://<public staging backend host>

3. Deploy the backend to staging and point a test Expo build at it. Make sure POST /api/checkout/callback/<uuid> reaches Flask over HTTPS without redirects or login. The backend verifies the posted token against its own record, then retrieves the result directly from iyzico and verifies the signature. See [Checkout Form](https://docs.iyzico.com/en/payment-methods/checkoutform/cf-implementation/cf-initialize) and [signature validation](https://docs.iyzico.com/en/advanced/response-signature-validation).
4. With a Turkish test account, check saved and replaced addresses, free shipping, changed totals, browser close and resume, failed and successful test cards, 3DS, duplicate callbacks and fraud review. Expect a TEST reference without fulfillment or order email. The separate previous ordering method still creates orders. Never use real cards for tests.

## Before accepting money

Apply 20261228090000_order_billing.sql before deploying the backend. Release the native client after the backend. Set ADMIN_ORDER_PHONE explicitly in international format for invoice SMS, along with TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_SMS_NUMBER. Verify ADMIN_ORDER_EMAIL and the SMS recipient before enabling real traffic. The dedicated SMS contains the full invoice identity, including any TCKN supplied for invoicing. Web orders also retain their existing order summary SMS. Keep both inboxes private. Invoice collection does not issue a fiscal invoice.

The default mode is off. Only accounts with price access use checkout. Orders ship within Türkiye. The delivery address is the default billing address. Business checkout supplies a separate invoice address. Live checkout requires the account email and buyer identity number. Keep request bodies and payment URLs out of logs. Confirm billing and privacy requirements, production product prices, proxy IP handling, receipt delivery, stock and fulfillment with the merchant.

Reconcile all pending and review records with iyzico before switching environments. A timeout or invalid signature leaves a payment unresolved. Use the in-app status check and compare the basket UUID with merchant records. Manually resolve abandoned forms only after confirming expiry and no charge. Set up monitoring and reconciliation for missed callbacks, refunds and delayed reviews before rollout.

Live operation requires IYZICO_MODE=live, IYZICO_LIVE_ENABLED=true, IYZICO_LIVE_API_KEY, IYZICO_LIVE_SECRET_KEY and the correct public IYZICO_CALLBACK_BASE. Do not switch modes with in-flight payments. The existing unpaid order request endpoint remains available to older clients. Fulfill as prepaid only when linked to a verified live payment.

## Campaigns

Both preferences default to off. No campaign sender runs. Configure the Expo project and native push credentials before registering push tokens. Before sending any campaigns, integrate a sender with consent and opt-out checks, device lifecycle handling and WhatsApp template approval. Use the opted-in account phone only, never a delivery number.
