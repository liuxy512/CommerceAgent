# 数据来源和许可

## τ-bench Retail

[tau/retail.json](tau/retail.json) 由公开 τ-bench Retail 商品与模拟订单整理而来，保留商品、规格、订单状态、行价和重编码的模拟顾客索引。演示时间为虚构日期，价格显示为模拟人民币。tau/wiki.md 为参考政策，tau/zh.json 为中文改写。实际办理使用应用初始化的模拟店铺政策。[上游项目](https://github.com/sierra-research/tau-bench/tree/main/tau_bench/envs/retail) · [MIT 许可证及版权声明](tau/LICENSE.txt)

## UCI Online Retail

[uci.csv.gz](uci.csv.gz) 由 Daqing Chen 于 2015 年发布的 Online Retail 数据集转换而来。转换去除缺少关键字段或无效价格、数量的记录，重新编码顾客编号，保留取消记录。历史交易仅用于独立的只读检索。convert_uci.py 可重新生成归档，uci.json 记录原始文件和转换文件的校验值。[数据集与引用信息](https://doi.org/10.24432/C5BW33) · [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)
