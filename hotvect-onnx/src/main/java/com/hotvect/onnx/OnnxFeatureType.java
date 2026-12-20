package com.hotvect.onnx;

import com.hotvect.api.data.ValueType;

public sealed interface OnnxFeatureType extends ValueType
        permits OnnxFeatureType.FloatScalar,
                OnnxFeatureType.IntScalar,
                OnnxFeatureType.LongScalar,
                OnnxFeatureType.BoolScalar,
                OnnxFeatureType.Float1dTensor,
                OnnxFeatureType.Int1dTensor,
                OnnxFeatureType.Long1dTensor,
                OnnxFeatureType.Bool1dTensor,
                OnnxFeatureType.Float2dTensor,
                OnnxFeatureType.Int2dTensor,
                OnnxFeatureType.Long2dTensor,
                OnnxFeatureType.Bool2dTensor,
                OnnxFeatureType.Float3dTensor,
                OnnxFeatureType.Int3dTensor,
                OnnxFeatureType.Long3dTensor,
                OnnxFeatureType.Bool3dTensor {
    String onnxDTypeName();

    int[] shape();

    default boolean isTensor() {
        return shape().length != 0;
    }

    record FloatScalar() implements OnnxFeatureType {
        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return float.class;
        }

        @Override
        public String onnxDTypeName() {
            return "float32";
        }

        @Override
        public int[] shape() {
            return new int[0];
        }
    }

    record IntScalar() implements OnnxFeatureType {
        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return int.class;
        }

        @Override
        public String onnxDTypeName() {
            return "int32";
        }

        @Override
        public int[] shape() {
            return new int[0];
        }
    }

    record LongScalar() implements OnnxFeatureType {
        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return long.class;
        }

        @Override
        public String onnxDTypeName() {
            return "int64";
        }

        @Override
        public int[] shape() {
            return new int[0];
        }
    }

    record BoolScalar() implements OnnxFeatureType {
        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return boolean.class;
        }

        @Override
        public String onnxDTypeName() {
            return "bool";
        }

        @Override
        public int[] shape() {
            return new int[0];
        }
    }

    record Float1dTensor(int d0) implements OnnxFeatureType {
        public Float1dTensor {
            requirePositive(d0);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return float[].class;
        }

        @Override
        public String onnxDTypeName() {
            return "float32";
        }

        @Override
        public int[] shape() {
            return new int[]{d0};
        }
    }

    record Int1dTensor(int d0) implements OnnxFeatureType {
        public Int1dTensor {
            requirePositive(d0);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return int[].class;
        }

        @Override
        public String onnxDTypeName() {
            return "int32";
        }

        @Override
        public int[] shape() {
            return new int[]{d0};
        }
    }

    record Long1dTensor(int d0) implements OnnxFeatureType {
        public Long1dTensor {
            requirePositive(d0);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return long[].class;
        }

        @Override
        public String onnxDTypeName() {
            return "int64";
        }

        @Override
        public int[] shape() {
            return new int[]{d0};
        }
    }

    record Bool1dTensor(int d0) implements OnnxFeatureType {
        public Bool1dTensor {
            requirePositive(d0);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return boolean[].class;
        }

        @Override
        public String onnxDTypeName() {
            return "bool";
        }

        @Override
        public int[] shape() {
            return new int[]{d0};
        }
    }

    record Float2dTensor(int d0, int d1) implements OnnxFeatureType {
        public Float2dTensor {
            requirePositive(d0);
            requirePositive(d1);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return float[][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "float32";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1};
        }
    }

    record Int2dTensor(int d0, int d1) implements OnnxFeatureType {
        public Int2dTensor {
            requirePositive(d0);
            requirePositive(d1);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return int[][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "int32";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1};
        }
    }

    record Long2dTensor(int d0, int d1) implements OnnxFeatureType {
        public Long2dTensor {
            requirePositive(d0);
            requirePositive(d1);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return long[][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "int64";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1};
        }
    }

    record Bool2dTensor(int d0, int d1) implements OnnxFeatureType {
        public Bool2dTensor {
            requirePositive(d0);
            requirePositive(d1);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return boolean[][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "bool";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1};
        }
    }

    record Float3dTensor(int d0, int d1, int d2) implements OnnxFeatureType {
        public Float3dTensor {
            requirePositive(d0);
            requirePositive(d1);
            requirePositive(d2);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return float[][][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "float32";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1, d2};
        }
    }

    record Int3dTensor(int d0, int d1, int d2) implements OnnxFeatureType {
        public Int3dTensor {
            requirePositive(d0);
            requirePositive(d1);
            requirePositive(d2);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return int[][][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "int32";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1, d2};
        }
    }

    record Long3dTensor(int d0, int d1, int d2) implements OnnxFeatureType {
        public Long3dTensor {
            requirePositive(d0);
            requirePositive(d1);
            requirePositive(d2);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return long[][][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "int64";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1, d2};
        }
    }

    record Bool3dTensor(int d0, int d1, int d2) implements OnnxFeatureType {
        public Bool3dTensor {
            requirePositive(d0);
            requirePositive(d1);
            requirePositive(d2);
        }

        @Override
        public boolean hasNumericValues() {
            return true;
        }

        @Override
        public Class<?> getJavaType() {
            return boolean[][][].class;
        }

        @Override
        public String onnxDTypeName() {
            return "bool";
        }

        @Override
        public int[] shape() {
            return new int[]{d0, d1, d2};
        }
    }

    private static void requirePositive(int dimension) {
        if (dimension <= 0) {
            throw new IllegalArgumentException("ONNX tensor dimension must be > 0 (was " + dimension + ")");
        }
    }
}
