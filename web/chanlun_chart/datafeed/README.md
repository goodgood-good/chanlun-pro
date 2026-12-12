# TradingView 行情适配器

适配器使用 TypeScript 实现 TradingView 的 Datafeed API，并通过 UDF 协议读取本项目的行情。类型声明位于本目录的 `datafeed-api.d.ts`。协议说明见 [UDF](https://www.tradingview.com/charting-library-docs/latest/connecting_data/UDF) 和 [Datafeed API](https://www.tradingview.com/charting-library-docs/latest/connecting_data/Datafeed-API)。

在本目录执行构建。

```powershell
npm install
npm run build
```

修改 `src/` 中的源码。构建时，`npm run compile` 将 TypeScript 编译到 `lib/`，再由 `npm run bundle-js` 生成网页实际加载的 [bundle.js](../cl_app/static/datafeeds/udf/dist/bundle.js)。源码变更后应同步提交生成的文件。

默认生成便于调试的版本。需要压缩时，将环境变量 `ENV` 设为 `production` 后重新执行 `npm run build`。
