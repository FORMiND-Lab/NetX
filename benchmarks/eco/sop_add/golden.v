module top(a, b, c, d, f);
  input a, b, c, d;
  output f;
  and g1(w1, a, b);
  and g2(w2, c, d);
  or  g3(f, w1, w2);
endmodule
