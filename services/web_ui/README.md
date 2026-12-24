# React + TypeScript + Vite

## Đánh giá câu trả lời

Like/Dislike được lưu theo câu trả lời trong lịch sử hội thoại. Bấm lại nút
đang chọn để bỏ đánh giá; bấm nút còn lại để đổi. Nếu chưa lưu được, giao diện
giữ lựa chọn và báo lỗi: bấm lại cùng nút để thử lưu thủ công. Câu trả lời
được tạo lại thành công bắt đầu chưa được đánh giá. Đánh giá cũ chỉ lưu trong
trình duyệt trước khi cập nhật không được tự chuyển lên server.

Trong mục Quản trị → Đánh giá, số Like, Dislike và tỷ lệ hài lòng được tính
từ đánh giá hiện tại của các câu trả lời hoàn tất thuộc hội thoại chưa xóa.
Tỷ lệ bằng số Like chia tổng Like và Dislike; chưa có đánh giá thì không tính tỷ lệ.

## Xuất Excel đối chiếu BL

Khi xuất báo cáo, hệ thống lấy lại `Delivery To` từ hai chứng từ nguồn hiện
tại để khôi phục nội dung bị rút gọn. Nếu ranh giới trên BL không rõ, Excel có
thể hiển thị phần đầu khớp bố cục, đánh dấu cần kiểm tra và cảnh báo dữ liệu
có thể chưa đầy đủ. Nếu không khôi phục được, ô được đánh dấu chưa xác định;
hệ thống không đoán thêm dữ liệu. Các hạng mục khác vẫn dùng nội dung câu trả lời.

This template provides a minimal setup to get React working in Vite with HMR and some Oxlint rules.

Currently, two official plugins are available:

- [@vitejs/plugin-react](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react) uses [Oxc](https://oxc.rs)
- [@vitejs/plugin-react-swc](https://github.com/vitejs/vite-plugin-react/blob/main/packages/plugin-react-swc) uses [SWC](https://swc.rs/)

## React Compiler

The React Compiler is not enabled on this template because of its impact on dev & build performances. To add it, see [this documentation](https://react.dev/learn/react-compiler/installation).

## Expanding the Oxlint configuration

If you are developing a production application, we recommend enabling type-aware lint rules by installing `oxlint-tsgolint` and editing `.oxlintrc.json`:

```json
{
  "$schema": "./node_modules/oxlint/configuration_schema.json",
  "plugins": ["react", "typescript", "oxc"],
  "options": {
    "typeAware": true
  },
  "rules": {
    "react/rules-of-hooks": "error",
    "react/only-export-components": ["warn", { "allowConstantExport": true }]
  }
}
```

See the [Oxlint rules documentation](https://oxc.rs/docs/guide/usage/linter/rules) for the full list of rules and categories.
